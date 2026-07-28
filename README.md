# USB Device Inventory & Activity Logger

Lists connected USB/removable drives on a Windows PC (storage, filesystem,
health) and keeps a persistent audit log of who plugged in what and when.
Built for managing shared hospital PCs.

## What it does

- **Live drive list** — shows every currently connected removable drive:
  letter, volume label, filesystem, and a used/total storage bar.
- **Automatic monitoring** — starts watching for USB insert/remove events as
  soon as the app opens (polls every 2 seconds). Toggle it off/on from the
  sidebar.
- **Audit log** — every connect/disconnect event is written to
  `usb_activity_log.csv` next to the app, with:
  - Timestamp
  - Windows username and hostname of the machine
  - Drive letter, volume label, filesystem, capacity
  - USB device model and serial number (when it can be determined)
- The log persists across restarts — reopening the app loads the existing
  history into the Activity Log panel.
- **Export CSV** button to save/share a copy of the log.

## Notes on device pairing

When exactly one USB storage device is connected, the tool pairs the drive
letter directly to that device's model and serial number. If multiple USB
storage devices are connected at once, it logs the drive info plus the full
list of currently-attached USB devices for manual review, since Windows
doesn't expose a simple 1:1 mapping between "logical drive" and "physical
USB device" without deeper WMI association queries.

## Requirements

- Windows 10/11
- Python 3.8+
- **No Administrator rights required** — reading drive and device info is a
  normal-user operation, so this runs fine under a regular hospital login.

## Files

| File                    | Purpose                                   |
|-------------------------|---------------------------------------------|
| `usb_inventory.py`      | The application                            |
| `app_icon.ico`          | App icon (same one used by the other tools)|
| `usb_activity_log.csv`  | Auto-created on first run; the audit trail |

Keep `usb_inventory.py` and `app_icon.ico` in the same folder.

## Running it

```
pip install customtkinter pillow
python usb_inventory.py
```

## Building a standalone .exe

```
pip install customtkinter pillow pyinstaller

pyinstaller --onefile --noconsole --icon=app_icon.ico ^
    --add-data "app_icon.ico;." --name "USB_Inventory_Logger" usb_inventory.py
```

The finished executable will be at `dist\USB_Inventory_Logger.exe`. The log
file will be created next to wherever the .exe is run from.
