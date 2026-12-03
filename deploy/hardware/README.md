# HARDWARE-mode broker credentials

1. Generate per-device credentials (written to `deploy/hardware/secrets/`, which is git-ignored):

   ```sh
   python deploy/hardware/make_credentials.py --pads A1,A4   # omit --pads if no Vertiport_Pads
   ```

2. Copy `secrets/passwd` and `secrets/acl` to `/etc/mosquitto/boneyard/` on the broker host
   (owner `mosquitto`, mode 0600) and start Mosquitto with `skeleton-core/broker/mosquitto.hardware.conf`.
3. Provision each ESP32 and MAVLink_Bridge Unit with its entry from `secrets/credentials.json`.
4. Load `secrets/core.env` into the Core_Engine environment.

Never commit anything from `secrets/`. Rerun with `--force` to rotate all credentials.
