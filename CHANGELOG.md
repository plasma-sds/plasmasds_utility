# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Until 1.0, a release that raises the second number (0.1 to 0.2) may change the interface.

## [Unreleased]

### Added

- In a terminal, the `WARNING` and `ERROR` prefixes printed to stderr are coloured yellow and red, also in Windows consoles, where the utility switches colour on; `NO_COLOR` turns this off, and notebooks and the log file stay plain ([#24](https://github.com/plasma-sds/plasmasds_utility/issues/24)).
- Private downloads (SFTP) resume: a failed or interrupted download keeps what it received in a partial file next to the target, and the next attempt or `get()` continues it; a lock file keeps two processes from downloading the same file, and `DataClient.remove_partial_files()` removes partial files left behind ([#53](https://github.com/plasma-sds/plasmasds_utility/issues/53)).
- Uploads resume: an upload is written to a staged file in a staging folder on the server (the setting `staging_root`, `.plasmasds_partial` by default) and renamed into place when complete; a failed or interrupted upload keeps the staged file, the next upload of the same local file continues it, and `DataClient.remove_partial_files(server=True)` removes staged files unchanged for an hour ([#54](https://github.com/plasma-sds/plasmasds_utility/issues/54)).
- Public downloads (HTTPS) resume: a failed or interrupted download keeps its partial file, and the next attempt or `get()` asks the server only for the rest, with a `Range` request whose `If-Range` date makes the server send the whole file instead if it has changed ([#55](https://github.com/plasma-sds/plasmasds_utility/issues/55)).

### Changed

- A process that asks for a private file while another process downloads it gets a `TransferError` at once, instead of downloading the file a second time ([#53](https://github.com/plasma-sds/plasmasds_utility/issues/53)).
- A process or thread that asks for a public file while another one downloads it gets a `TransferError` at once, instead of downloading the file a second time ([#55](https://github.com/plasma-sds/plasmasds_utility/issues/55)).

## [0.1.0] - 2026-10-15

The first release.

### Added

- `DataClient`, one per client package and its prefix on the server:
  - `get()` downloads a file when it is missing locally: private data over SFTP with an SSH key, public data over HTTPS without one, with public data as an announced fallback for private data.
    `update="never"` (the default), `"if_newer"` or `"force"` selects whether the server is asked for a newer copy.
  - `check_updates()` checks every local file of the client against the server.
  - `upload()` uploads a local file, replacing a file on the server only when `archive_to` names the key to keep the old one under.
  - `on_server()` asks whether the server has a file, without downloading it; `local_path()` and `client_dir()` tell where files are stored locally.
  - `set_working_dir()` and `clear_working_dir()` choose the client's local directory.
- `set_ssh_key()` saves the SSH key for private data, and `check_connection()` tests access to the data server over HTTPS and over SFTP.
- `show_public_fallbacks()` lists the files for which public data was used in place of private data.
- Exception classes: `PlasmasdsUtilityError` and its subclasses `ConfigError`, `PathError`, `TransferError`, `AuthError` and `AlreadyOnServerError`.
- Settings: packaged defaults with a per-user JSON file of overrides, and the environment variables `PLASMASDS_DATA_DIR`, `PLASMASDS_SERVER_ACCESS` and `PLASMASDS_QUIET`.
- A rotating log file, and progress notices for transfers of 50 MB or more.
- Safety: SSH host keys are verified, transfers have timeouts and bounded retries, downloads are moved into place atomically, and data keys cannot leave their base directory.

[Unreleased]: https://github.com/plasma-sds/plasmasds_utility/compare/v0.1.0...development
[0.1.0]: https://github.com/plasma-sds/plasmasds_utility/releases/tag/v0.1.0
