# Sync

The Music Library is the source of truth. Sync exports a selection to a folder, usually the Music folder on a player. A separate, optional step copies discoveries into Inbox. Only Auto-Ingest can admit those tracks to the library.

## Working agreement

1. Choose a mounted folder or a saved device. Remember the player and the storage separately when identifiers are available. A card reader can present the same card. Ask before associating it with another player. A connection can offer setup, one use or ignore. It never starts a transfer.
2. Start with global defaults, apply the profile, then allow changes just for this run. Default to Update, album artist / album, title only, original audio and standard verification. Choose a positive reserve in bytes or as a percentage, initially 2 GiB.
3. Read local tags and compare the current trees with the last verified inventory for this storage and folder. Sync uses no online lookup, decoded audio matching or fingerprinting. Preserve edition, disc, recording version, album and single distinctions. A better-looking encode goes to Inbox for evaluation. File extensions alone cannot establish quality.
4. Preview without changing music, Inbox, inventory or trash. Show paths, reasons, conflicts and space. Allow skipping individual operations and excluding artists, albums or tracks. Keep removed albums off that device. A future playlist can explicitly include just one track. Playlist selection and player development are separate work.
5. Apply only the selected operations, after checking the device, paths and inputs again. Ask separately about destructive work. Recompute space after trash cleanup. Preserve the reserve even while creating temporary copies. If space runs short, let the user narrow the selection.
6. Verify the destination against the prepared copy. Record successful transfers locally. Keep one current inventory per destination, even when its mount point moves. Full verification also checks existing copies. Report changes, errors, bytes and discoveries. Offer a fresh preview for retries and safe ejection where supported.

## Boundaries

- Add Only leaves existing files alone. Update also reorganizes verified copies and refreshes managed files. Mirror can additionally propose removing unchanged, previously synchronized files missing from the library. Skipping something in the preview never authorizes deletion.
- Scan only inside the selected destination. An optional, explicitly approved trash directory is a separate boundary. Empty its contents only after verifying the storage and confirming the plan. Preserve the directory. Never traverse links, system folders or nested mounts. Failed, incomplete or empty library scans cannot authorize removals.
- Keep audio in its original encoding. Apply artwork settings to copies only. Use JPEG for the H2. Distinguish filename collisions with disc or track suffixes.
- Pause at safe points. Cancel now or finish the current album. Keep verified files. An incomplete transfer is distinct from a user removal.
- Serialize transfers with import, review writes and library maintenance. Busy requests may queue a fresh preview, with a remembered preference. A queued request cannot authorize writes.

## Acceptance checks

Run the isolated suite against generated tracks, disposable storage and an empty network. Verify repeat sync, renames, edition boundaries, interrupted copies, stale previews, read-back failures, space limits, trash containment and review preservation. Compare audio packets before and after artwork changes.

Before merging to main, try a spare folder on the Legion, then a backed-up card. Test the H2 JPEG display, switching readers, unplugging during a transfer, reconnecting, a second sync, free space and ejection. Check phone storage independently. A Dolphin MTP location needs a filesystem mount that supports the required operations. Never substitute a local directory for a disconnected device.
