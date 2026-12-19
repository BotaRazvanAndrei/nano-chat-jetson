# Contributing

Thanks for your interest. This is a small hobby project, so keep it simple.

## Reports from other boards are the most useful thing

Nano Chat was built and tested on one Jetson Nano 2GB. If you try it on another board,
please open an issue with:

- the board and RAM (`cat /proc/device-tree/model; free -h`)
- the JetPack / L4T version (`cat /etc/nv_tegra_release`)
- the output of `jetson/profile.sh`
- whether the build was CPU or CUDA (`cat /usr/local/share/nano-chat/llama-build`)
- what worked, what did not, and the error text
- speeds if you have them: the words/s line under an answer, per model

Please remove anything private before you paste logs: user names, host names, Wi-Fi
names, IP addresses, and anything from your chats or memory files.

## Changes

- Open an issue first for anything bigger than a small fix, so we can agree on the idea.
- The app runs on the board's system Python 3.6 with the standard library only. Do not
  add packages. `python3 app/tests/check_py36.py app/*.py` catches newer syntax.
- Run the tests before sending a change:
  ```
  cd app && python3 -m unittest discover -s tests -v
  bash app/tests/smoke.sh            # app + mock engine on ports 18080/18000 (MOCK_PORT, NANO_PORT)
  bash jetson/tests/test-profiles.sh # setup scripts, every board profile, dry runs
  ```
- Shell scripts should pass `bash -n` (and `shellcheck` if you have it) and work with
  macOS's bash 3.2 for the dry runs.
- Keep the 2GB tier exactly as it is unless you tested the change on a 2GB board.
- Screenshots: `scripts/screenshots.sh` rebuilds them from the current app with
  made-up demo data. Never use real chats.

By contributing you agree that your work is published under the MIT license of this
repository.
