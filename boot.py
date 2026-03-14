import storage

# Minimal boot mode: keep CIRCUITPY writable on-device so weather cache can be updated.
storage.remount("/", readonly=False)
print("BOOT: Internal cache mode (rw filesystem).")
