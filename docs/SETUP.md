# Setup: from a blank card to a working chat

This walks through the whole setup the way it was done on a Jetson Nano 2GB, with no
monitor or keyboard attached to the board. Other Jetsons work the same way after
flashing; the scripts detect the board and pick settings for it.

Time: about 1.5 to 2 hours, mostly waiting. Building llama.cpp takes about 40 minutes on
the Nano 2GB.

You type commands in two places, marked like this:

- **computer:** a terminal on your Mac, Linux PC or Windows PC
- **board:** a terminal on the Jetson, over SSH

Throughout, `<user>` is the user name and `<board>` the host name you choose on first
boot (for example `nano`).

## 1. Flash JetPack

Get JetPack onto the board's card or drive. [HARDWARE.md](HARDWARE.md) links NVIDIA's
instructions for each board and says which JetPack each one can run.

**Nano 2GB from a Mac** (this repository has a script for it):

1. Download the **Jetson Nano 2GB Developer Kit SD Card Image** (JetPack 4.6.1) from
   NVIDIA's [download center](https://developer.nvidia.com/embedded/downloads) into the
   `image/` folder of this repository. It is a 6 GB zip; `image/` is ignored by git.
2. Put the card in the Mac and find its disk number:
   ```
   diskutil list external
   ```
3. Write the image (this erases the whole card):
   ```
   sudo scripts/flash-sd.sh disk4                      # the image in image/ (Nano 2GB)
   sudo scripts/flash-sd.sh disk4 path/to/image.zip    # any other image (.zip or .img)
   ```
   The script refuses internal disks and disks smaller than 30 GB, asks you to type
   the disk name again, unmounts the card, writes the image (10 to 30 minutes) and reads
   it back to check it.

On Windows or Linux, use [balenaEtcher](https://etcher.balena.io/) as in NVIDIA's guide.

**A card with old data on it** (for example from a Raspberry Pi or a camera): flashing
replaces everything on it, old partitions included, so copy off anything you want to
keep first. Check the disk number twice: `diskutil list external` shows the card's size
and its old partition names.

**Known issue:** some older Nano 2GB boards do not finish the first boot with JetPack
4.6.1. If yours stays dark, flash JetPack 4.6, boot it once and leave it on for about
30 minutes (it updates the board's firmware), then flash 4.6.1 again.

Put the card in the slot under the module (Nano), or the drive in its slot.

## 2. First boot without a monitor (serial console)

On first boot, JetPack runs a setup wizard. Without a monitor, you answer it over the
USB cable, which shows up on your computer as a serial port.

1. Connect the board's USB **data** port to your computer (micro-USB on the Nano and
   Xavier NX, USB-C on Orin kits), then plug in the power. Wait about a minute.
2. **computer:** open the console:
   ```
   scripts/connect-serial.sh
   ```
   This finds the port (`/dev/cu.usbmodem*` on a Mac, `/dev/ttyACM*` on Linux) and runs
   `screen -U <port> 115200`. On Windows, find the COM port in Device Manager and open
   it in PuTTY at 115200 baud.
3. Press Enter if the screen stays empty.
4. Answer the wizard:
   - license: accept
   - language and locale: **English (United States)** (see the note below)
   - keyboard: any
   - time zone: yours
   - user name, password, computer name (the `<board>` name, e.g. `nano`)
   - partition size: the **maximum**
   - swap (if asked): 4 GB is fine
   - power mode (if asked): MAXN
5. When the board reboots to a login prompt, quit screen: `Ctrl-A`, then `K`, then `y`.

**Garbled text** (boxes, lines of odd characters instead of the wizard's frames): the
terminal is not in UTF-8. Quit and start again with `screen -U` (the script does this),
then press Enter to redraw. In other terminals, set the character set to UTF-8.

**Pick an English locale.** With a non-English locale, numbers come out with decimal
commas (`1,9G` instead of `1.9G`), which breaks scripts that read command output. If it
already happened, fix it on the board and reboot:
```
echo 'LANG=en_US.UTF-8' | sudo tee /etc/default/locale
sudo reboot
```
(The setup scripts also force `LC_NUMERIC=C` for themselves.)

## 3. Network and SSH

**computer:** while the USB cable is connected, the board is reachable at a fixed address:
```
ssh <user>@192.168.55.1
```

Then give it a network:

- **Ethernet:** plug in the cable. Done.
- **Wi-Fi** (**board**):
  ```
  nmcli device wifi list
  sudo nmcli device wifi connect "<network name>" password "<wifi password>"
  ```
  If the list is empty, the Wi-Fi interface may be down. Bring it up and try again:
  ```
  sudo ip link set wlan0 up
  nmcli device wifi list
  ```

**Check the clock** (**board**): `date`. A board that was never online can be years behind,
and then downloads fail with certificate errors ("certificate is not yet valid"). Once
the board is online, NTP fixes it within a minute; if not:
```
sudo timedatectl set-ntp true
timedatectl            # "System clock synchronized: yes"
```

Now unplug the USB cable and connect over the network (**computer**):
```
ssh <user>@<board>.local
```
If `.local` names do not work on your network, use the address from `hostname -I` on the
board. Optional, so you don't type the password every time: `ssh-copy-id <user>@<board>.local`.

## 4. Copy the setup to the board

**computer**, in this repository:
```
scripts/deploy.sh <user>@<board>.local
```
This copies `jetson/` to `~/nano-chat-setup/` and `app/` to `~/nano-chat/` on the board.
It never touches `~/nano-chat/memory/` (your chats and memory), so it is safe to run again
for updates.

## 5. Check what the board will get

**board:**
```
cd ~/nano-chat-setup
./profile.sh
```
It prints the detected board, RAM, JetPack, the tier, the models it will download, the
build type (CPU or CUDA) and the settings. To change anything (models, context size,
port, keeping the desktop, ...):
```
cp nano-chat.conf.example nano-chat.conf
nano nano-chat.conf
./profile.sh            # check the result
```
Every key is explained in the file and in [CUSTOMIZE.md](CUSTOMIZE.md).

Every setup script takes `--dry-run`, which prints what it would do and changes nothing.

## 6. Run the setup scripts

Use `tmux` so a long step keeps running if SSH drops (`sudo apt install tmux` if it is
missing; reattach with `tmux attach`). **board:**

```
cd ~/nano-chat-setup
./02-system.sh          # desktop off, power mode, swap, zram, Wi-Fi power saving off
sudo reboot
./02-system.sh          # once more after the reboot: it checks free RAM
./03-build-llama.sh     # builds llama-server (about 40 min on the Nano 2GB)
./04-models.sh          # downloads and checks the models, then tries each one
./05-services.sh        # installs and starts the services
./06-always-on.sh       # watchdogs, so it keeps running 24/7 (step 7)
```

Each script ends with a "Done when" check and tells you if something is missing. All of
them are safe to run again.

What they install:

| Service | What it does |
|---|---|
| `llama-server.service` | the AI engine on `127.0.0.1:8080`, loads models on demand |
| `nano-chat.service` | the chat page and its API on port 8000 |
| `nano-compact.timer` | the nightly memory job at 03:00 (`compact.py`) |
| `nano-memguard.service` | frees RAM before the board locks up (`06`) |
| `nano-netwatch.timer` | checks the network and the chat page every minute (`06`) |

## 7. Keep it running 24/7

**board:** `./06-always-on.sh` (after `./05-services.sh`). It sets the board up to get
itself out of trouble with nobody there:

| Layer | What it does |
|---|---|
| Hardware watchdog | systemd feeds the board's watchdog chip; if the kernel or systemd hangs, the chip resets the board. systemd asks for 20 s; the chip rounds it to a timeout it supports (the Nano 2GB's max77620 watchdog: 64 s, see `journalctl -b \| grep -i watchdog`). A shutdown that hangs is cut off after 2 min. |
| Kernel panic | reboot after a kernel panic or oops instead of staying frozen |
| `nano-memguard` | when free RAM stays below about 5% for 10 s (99 MB on the Nano 2GB), the kernel kills a model process and the engine reloads it on the next message. If 3 kills in 10 minutes don't help, it reboots. |
| `nano-netwatch` | every minute: ping the router and ask the chat page. Wi-Fi off and on after 3 failed minutes, NetworkManager restarted after 6, reboot after 10. The chat app is restarted after 3 minutes without an answer. |
| No sleep | suspend and hibernate are switched off |
| Journal on disk | logs survive a reboot, up to 64 MB |
| Restart always | `llama-server` and `nano-chat` are restarted whatever made them stop (in `05`'s units) |

Reboots are limited: never in the first 15 minutes after boot and at most once an hour.
The network watch reboots only if the network worked at some point since boot, so a
router that is down or Wi-Fi that was never set up cannot cause a reboot loop.

Check the memory guard's numbers after a day of normal use; the threshold should be well
below the lowest value it has seen:
```
nano-memguard --report
```

All settings are in `nano-chat.conf` ("Always on"); `./06-always-on.sh --uninstall`
removes everything it added and restores what was there before. If your router does not
answer ping, the script says so: set `NETWATCH_TARGET` to something on your network that
does.

## 8. Chat

Open `http://<board>.local:8000` on a phone or computer on the same network. On a phone,
"Add to Home Screen" makes it look like an app.

The first message after a model switch takes 20 to 40 s while the model loads.

To use it away from home, see "Remote access" in the [README](../README.md#remote-access).

## Updating

**computer:** `git pull`, then `scripts/deploy.sh <user>@<board>.local --restart`.
If the update changed anything in `jetson/`, also run the changed scripts on the board
(usually `./05-services.sh`).

## Logs and checks

**board:**
```
systemctl status llama-server nano-chat
journalctl -u nano-chat -n 50 --no-pager
journalctl -u llama-server -n 50 --no-pager
journalctl -u nano-compact -n 50 --no-pager      # the nightly job
journalctl -t nano-memguard -t nano-netwatch     # what the watchdogs did
journalctl -b -1 -n 100 --no-pager               # the end of the previous boot
curl -s http://127.0.0.1:8080/v1/models          # what the engine has
nano-memguard --report                           # free RAM and the guard's thresholds
free -h
```
More in the README's [Troubleshooting](../README.md#troubleshooting).
