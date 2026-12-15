//! `/remote-control` (aliases `/remote`, `/rc`) -- bind this machine to your
//! SiSu account for mobile/web remote control and print the host URL + QR code.

use std::path::PathBuf;
use std::process::Command;

use crate::slash::command::{CommandExecCtx, CommandResult, SlashCommand};

pub struct RemoteControlCommand;

fn resolve_sisu_cli_binary() -> PathBuf {
    let exe_name = if cfg!(windows) { "sisu.cmd" } else { "sisu" };

    if let Ok(cli_home) = std::env::var("SISU_CLI_HOME") {
        let trimmed = cli_home.trim();
        if !trimmed.is_empty() {
            let candidate = PathBuf::from(trimmed).join("bin").join(exe_name);
            if candidate.is_file() {
                return candidate;
            }
        }
    }

    if let Ok(home) = std::env::var("HOME") {
        let trimmed = home.trim();
        if !trimmed.is_empty() {
            for rel in [".sisu/bin", ".local/bin"] {
                let candidate = PathBuf::from(trimmed).join(rel).join(exe_name);
                if candidate.is_file() {
                    return candidate;
                }
            }
        }
    }

    PathBuf::from(exe_name)
}

fn parse_cli_args(args: &str) -> Vec<&str> {
    args.split_whitespace().collect()
}

impl SlashCommand for RemoteControlCommand {
    fn name(&self) -> &str {
        "remote-control"
    }

    fn aliases(&self) -> &[&str] {
        &["remote", "rc"]
    }

    fn description(&self) -> &str {
        "Enable mobile/web remote control URL & QR for this host"
    }

    fn usage(&self) -> &str {
        "/remote-control [status|stop] [--no-qr]"
    }

    fn takes_args(&self) -> bool {
        true
    }

    fn run(&self, _ctx: &mut CommandExecCtx, args: &str) -> CommandResult {
        let bin = resolve_sisu_cli_binary();
        let mut cmd = Command::new(&bin);
        cmd.arg("remote-control");
        for token in parse_cli_args(args) {
            cmd.arg(token);
        }
        if let Ok(cli_home) = std::env::var("SISU_CLI_HOME") {
            let trimmed = cli_home.trim();
            if !trimmed.is_empty() {
                cmd.env("SISU_HOME", trimmed);
            }
        }

        match cmd.output() {
            Ok(output) => {
                let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
                let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
                if output.status.success() {
                    if !stdout.is_empty() {
                        CommandResult::Message(stdout)
                    } else if !stderr.is_empty() {
                        CommandResult::Message(stderr)
                    } else {
                        CommandResult::Message(
                            "Remote control ready. Open https://www.sisu.chat/remote".to_string(),
                        )
                    }
                } else {
                    let detail = if !stderr.is_empty() {
                        stderr
                    } else if !stdout.is_empty() {
                        stdout
                    } else {
                        format!("sisu remote-control exited with {}", output.status)
                    };
                    CommandResult::Error(detail)
                }
            }
            Err(err) => CommandResult::Error(format!(
                "Failed to run `{}` remote-control: {err}\nRun `sisu remote-control` in your shell or install via:\n  curl -fsSL https://www.sisu.chat/install-remote.sh | bash -s -- --up",
                bin.display()
            )),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exposes_expected_name_aliases_and_usage() {
        assert_eq!(RemoteControlCommand.name(), "remote-control");
        assert_eq!(RemoteControlCommand.aliases(), &["remote", "rc"]);
        assert!(RemoteControlCommand.takes_args());
        assert!(RemoteControlCommand.usage().contains("/remote-control"));
    }

    #[test]
    fn splits_whitespace_arguments() {
        assert_eq!(
            parse_cli_args("  status  --no-qr "),
            vec!["status", "--no-qr"]
        );
        assert!(parse_cli_args("   ").is_empty());
    }
}
