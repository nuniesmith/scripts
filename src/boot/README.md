# Boot

`start-share-containers` starts the containers that Docker could not start
because sullivan's share was not there yet. The same service runs on oryx and
freddy.

```bash
sudo ./install.sh                                # once per host, and after a change
systemctl status start-share-containers          # running = still waiting for something
journalctl -b -u start-share-containers          # what it waits for, what it started
```

## Why

On 2026-12-24 oryx rebooted and Emby, Parlour and Immich stayed down. Docker
started its containers 3 seconds before the network had an address, so mounting
the share failed ("network is unreachable"). Docker tries a container once at
boot and does not retry when the START fails, whatever its restart policy.

Making Docker wait for the network would not be enough. After a power cut
sullivan can come up later than oryx and freddy, and requiring a network
adapter can hold up the boot when a cable is unplugged.

## What it does

1. Lists the containers that use the share, have the restart policy `always`
   or `unless-stopped`, and failed to start.
2. Waits until the share is really mounted and each folder they use has
   something in it. It never gives up, and the boot does not wait for it.
3. Starts them, and ends when none is left.

If sullivan is down, the apps stay down. That is on purpose: an app that sees
an empty folder marks its whole library as deleted.

A folder that is empty on purpose must be named in `MAY_BE_EMPTY` in the
service, or everything that uses it waits forever. Today that is `edu`.

## Containers someone stopped

Docker keeps an error on a container whose start failed, and none after
`docker stop`, so stopped containers are left alone. Checked on Docker 29.5.3
by restarting a throwaway daemon with the folder gone. Two limits:

- **Policy `always`** makes Docker itself start a stopped container at every
  boot. If that start fails, it looks like any other and is started here too.
  Use `unless-stopped` for a container that must stay stopped.
- **`docker stop` on a container that is already down** leaves no trace. To
  keep one down while this service waits: `docker update --restart=no NAME`.
