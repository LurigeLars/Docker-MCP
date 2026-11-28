//! Scout credential files for an image without a shell. The host supervisor pipes a value in
//! with `docker exec -i <container> /dockerlocal-rs --write-secret <path>` and checks it with
//! `--secret-present`, exactly where it used `sh -c "umask 077; cat > ..."` and `test -s`.

use std::{io::Read, path::Path};

/// The only paths the subcommands accept: the two tmpfs files the Scout tools read.
const ALLOWED: [&str; 2] =
    ["/run/dockerlocal-secrets/scout_hub_user", "/run/dockerlocal-secrets/scout_hub_password"];
const MAX_BYTES: u64 = 8_192;
/// "No such secret". Not 1: docker exec itself exits 1 when the container is gone.
const ABSENT: i32 = 10;

/// Returns the process exit code for a secrets subcommand, or None when the arguments are not one.
pub fn run(args: &[String]) -> Option<i32> {
    let (command, path) = match args {
        [command, path] if command == "--write-secret" || command == "--secret-present" => (command, path),
        _ => return None,
    };
    let path = Path::new(path);
    if !ALLOWED.iter().any(|allowed| Path::new(allowed) == path) {
        eprintln!("secret path is not allowed");
        return Some(2);
    }
    Some(match command.as_str() {
        "--write-secret" => write(path, std::io::stdin()),
        _ => present(path),
    })
}

fn present(path: &Path) -> i32 {
    match std::fs::metadata(path) {
        Ok(m) if m.is_file() && m.len() > 0 => 0,
        Ok(_) => ABSENT,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => ABSENT,
        Err(_) => 4,
    }
}

fn write(path: &Path, input: impl Read) -> i32 {
    let mut value = Vec::new();
    if input.take(MAX_BYTES + 1).read_to_end(&mut value).is_err() || value.is_empty() || value.len() as u64 > MAX_BYTES {
        eprintln!("secret input is empty or too large");
        return 3;
    }
    let temp = path.with_extension("tmp");
    let result = (|| -> std::io::Result<()> {
        use std::{io::Write, os::unix::fs::OpenOptionsExt};
        let _ = std::fs::remove_file(&temp);
        // 0600 from creation: the value is never readable by anyone else, not even briefly.
        let mut file = std::fs::OpenOptions::new().write(true).create_new(true).mode(0o600).open(&temp)?;
        file.write_all(&value)?;
        std::fs::rename(&temp, path)
    })();
    match result {
        Ok(()) => 0,
        Err(error) => {
            let _ = std::fs::remove_file(&temp);
            eprintln!("secret write failed: {}", error.kind());
            4
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn only_the_two_secret_files_and_known_commands_are_accepted() {
        assert_eq!(run(&s(&[])), None);
        assert_eq!(run(&s(&["--serve"])), None);
        for path in ["/etc/passwd", "/run/dockerlocal-secrets/../x", "/run/dockerlocal-secrets/other", "scout_hub_user"] {
            assert_eq!(run(&s(&["--write-secret", path])), Some(2), "{path}");
            assert_eq!(run(&s(&["--secret-present", path])), Some(2), "{path}");
        }
    }

    #[test]
    fn writes_are_bounded_private_and_replace_the_old_value() {
        let dir = std::env::temp_dir().join(format!("secrets-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("scout_hub_user");
        assert_eq!(present(&path), ABSENT);
        assert_eq!(write(&path, &b"first"[..]), 0);
        assert_eq!(present(&path), 0);
        std::fs::write(dir.join("empty"), "").unwrap();
        assert_eq!(present(&dir.join("empty")), ABSENT);
        assert_eq!(write(&path, &b"second"[..]), 0);
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "second");
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(std::fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        assert_eq!(write(&path, &b""[..]), 3);
        assert_eq!(write(&path, &vec![b'x'; 8_193][..]), 3);
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "second");
        assert_eq!(write(&dir.join("missing-dir").join("f"), &b"v"[..]), 4);
        std::fs::remove_dir_all(dir).unwrap();
    }
}
