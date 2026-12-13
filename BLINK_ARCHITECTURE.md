# Optional idle sleep with Blink

## Feature request background

Multiple Minecraft instances can share a host and be active at different times. An empty JVM can keep several gigabytes resident even when there is little game activity. Stopping the instance returns that memory but removes its listener until someone starts it. An idle-sleep integration lets the instance keep the same player-facing endpoint, release most of the idle JVM's resident memory and resume the existing process when a player joins.

The proposed scope is an opt-in feature for native Linux deployments. An operator installs a supported Blink binary and delegates the memory controller to Fabricator's systemd unit. Fabricator retains its existing start, stop, restart, console, Java and backup paths. The prototype covers Vanilla, Fabric, Quilt, Forge and NeoForge configuration. The evidence below distinguishes launch mechanism tests from testing the actual loaders.

The decision to request from maintainers is whether optional native-Linux idle sleep fits Fabricator, and whether an operator-supplied Blink binary plus a systemd drop-in is the right dependency model. See [the operator setup](README.md#automatic-server-sleep-with-blink) and [Fabricator's contribution process](CONTRIBUTING.md).

## Design choices for review

| Choice | Reason |
|---|---|
| An optional Blink binary installed by the operator | The prototype can use a released binary and retain Fabricator's current installation and update behavior. It checks for Blink 2.3.0 or a compatible 2.x release. |
| A leaf below the Fabricator unit for each Blink run | The panel can keep its console pipes and lifecycle control. Separate systemd units would give each instance its own systemd service identity but would also require IPC for the pipes and lifecycle. |
| The same service account for the panel, Blink and Java | The integration can reuse Java selection, logs and JVM diagnostics under the native service's existing permissions. The cgroup is a memory-accounting boundary. The instance shares the current native install's Unix permissions. |
| Native Linux first | It provides a directly testable systemd delegation boundary and a host swap configuration. The container setup would need its own supported way to delegate a writable subtree. |

## Process and resource ownership

```mermaid
flowchart TD
    Players --> Listener["Blink on the server's existing address and port"]
    Panel["Fabricator ServerManager"] -->|Popen and console pipes| Listener
    Listener -->|loopback TCP and console pipes| Java["Minecraft JVM"]
    Unit["fabricator.service with Delegate=memory"] --> PanelGroup["Fabricator process leaf"]
    Unit --> ServerGroup["Dedicated leaf for this server run"]
    PanelGroup --- Panel
    ServerGroup --- Listener
    ServerGroup --- Java
```

The registry builds the normal Java argument list first. This retains the selected managed or custom Java, the heap and JVM arguments, the loader's JAR or argument-file launch, and Fabricator's Java compatibility checks. For an opted-in start, Fabricator creates a private Blink configuration and serializes that argument list for Blink's shell-style argument parser. Blink invokes the resulting arguments directly. Fabricator's tracked `Popen` is the proxy and its stdio still feeds Fabricator's normal console reader and player log parser. [Registry](backend/server/registry.py) · [Server manager](backend/server/manager.py) · [Blink launch code](https://github.com/kylianxdev/blinkmc/blob/v2.3.0/src/server.rs)

The service moves itself into a leaf before enabling the memory controller on the delegated parent. This works on systemd 249, which predates `DelegateSubgroup=`. A short child launcher moves itself into a freshly named server leaf, then replaces itself with Blink using `exec`. The Popen PID and pipes survive that transition. Java inherits the cgroup from Blink. A distinct leaf per run prevents an exit watcher from cleaning up a replacement instance's processes or resources. [Launcher](backend/server/blink.py) · [systemd delegation model](https://systemd.io/CGROUP_DELEGATION/)

The separate leaf matters because `memory.reclaim` applies to the whole cgroup. Blink skips reclaim if a process other than itself or its JVM in that cgroup uses more than 50 MiB resident. Fabricator checks the leaf control files for write access before launching. The service remains unprivileged and systemd still controls the entire service subtree. The prototype keeps zswap configuration at the host level and leaves Blink's later deep-sleep and automatic cold-stop phases disabled. [Blink reclaim implementation](https://github.com/kylianxdev/blinkmc/blob/v2.3.0/src/blink.rs) · [Linux cgroup v2 documentation](https://www.kernel.org/doc/html/latest/admin-guide/cgroup-v2.html)

## Configuration and network behavior

The persisted settings are `blinkEnabled`, `blinkSleepSeconds` and the nullable `blinkBackendPort`. The normal server port remains public. Fabricator either selects a free backend port at start or uses the fixed port from the record. It rejects configured collisions and tracks selected backend ports across servers in the same Fabricator process. The bind probe checks for conflicts with existing listeners and releases its socket before Minecraft binds, so a separate application could still claim that port in the interval.

Blink binds the public listener, then rewrites the required game listener, status and watchdog properties. Fabricator checks that it can read and write an existing properties file as UTF-8 before launch because Blink 2.3 can log a rewrite failure and continue. Fabricator writes the general server settings and disables Minecraft's own empty pause when saving an opted-in record. Saving with Blink disabled applies the normal bind address, public port, watchdog and idle settings again. The backend game connection stays on loopback. Minecraft Query is unavailable through this TCP proxy. The game sees the proxy address, which affects IP-based features inside the JVM. Existing Java authentication and whitelist settings continue to govern joining the game. [Settings route](backend/server/routes.py) · [Blink property handling](https://github.com/kylianxdev/blinkmc/blob/v2.3.0/src/action/start.rs)

## Runtime state, maintenance and failure handling

The existing `running` power state describes the managed instance, including an active Blink listener with a suspended JVM. The runtime projection adds `sleeping`, `blinkWaiting`, and the selected backend port. An API consumer can still use the ordinary power controls. The dashboard distinguishes **Sleeping** from **Waiting for a connection** when Blink is available but the JVM is absent. Keeping sleep out of the stored power state preserves the behavior of `autoStart=last`, world restore and other operations that must treat the instance as active. JVM PID, CPU, RSS and `jcmd` target the Java child, and TPS and heap probes pause while it is suspended.

If Blink reports an unsuccessful JVM exit on stderr while its listener stays up, the runtime also reports `blinkJvmExit` with Blink's exit detail. The panel shows **Minecraft exited** and the console explains that joining triggers a fresh start. The next online event clears the exit detail. A signal such as SIGKILL alone does not establish a cause, such as a kernel out-of-memory kill.

A player connection enters Blink's regular wake path. Blink sends `SIGCONT` to the JVM and updates its own proxy state. A standalone `SIGCONT` from Fabricator would leave that proxy state behind. A supported local administrative wake would require a Blink control interface which enters the same state transition without constructing a player login.

Stop sends `SIGTERM` to Blink, which resumes the JVM if needed and asks it to stop. Fabricator waits for the Blink process and checks that its leaf has drained. If graceful stop times out, or the proxy exits and leaves a JVM behind, Fabricator can kill the remaining processes in that run's leaf. Concurrent stop callers wait for the drain, and Delete checks the stop result before removing the server. With `KillMode=mixed`, systemd signals the panel first during service shutdown and retains a final cleanup path for the service subtree.

Backups with shutdown and restores use the same stop path before accessing the world and start the instance again when required. A shutdown backup records a warning if the server had to be forcibly stopped. An online backup can skip its live flush with a warning while the JVM is asleep. Blink attempts to flush before freezing and waits for a save confirmation. Blink 2.3 can still freeze when that confirmation times out, so automatic sleep does not imply a confirmed backup snapshot. [Backup logic](backend/backups/service.py) · [Restore logic](backend/backups/restore.py) · [Blink shutdown handler](https://github.com/kylianxdev/blinkmc/blob/v2.3.0/src/service/signal.rs)

## Validation and release boundary

The laboratory used arm64 Linux VMs, the released Blink 2.3.0 binary, a small synthetic Java server that implements the status and login exchanges needed for exercising the proxy, and fresh server data. This tests the real Blink process, OpenJDK, Fabricator's API, Linux signals and kernel memory accounting. It avoids dependence on a particular world or modpack.

- Ubuntu 24.04 with Linux 6.8 and systemd 255 exercised the complete API path and the reclaim path under a hardened systemd unit.
- Ubuntu 22.04 with Linux 6.8 HWE and systemd 249 exercised the complete API path using a service configured like the native installation. The same fixture ran through the ordinary JAR entry point and the NeoForge-style argument-file entry point. Stopping the entire Fabricator unit also caused a sleeping JVM to record a graceful shutdown.
- In the disk-swap reclaim probe on Ubuntu 22.04, the server leaf fell from about 386 MiB resident to 65 MiB, with about 332 MiB in swap. The zswap probe observed about 8 MiB in compressed storage, then successfully resumed the same JVM. A 64 MiB panel allocation was outside the server leaf.
- The API harness checks port selection, console commands, JVM PID and memory, the same PID across a wake, a new PID after restart, shutdown backup and restore, and behavior after either the proxy or JVM exits unexpectedly. A fixture that ignored `stop` exercised the forced cleanup path and confirmed that the backup recorded a warning and restarted the instance.
- The complete backend suite passed 1,697 tests. The frontend passed 13 tests and its production build completed. The added tests cover settings validation, cgroup drain ordering, generated configuration, version checks, backup warnings and distinct UI states.

For a real-server integration check, install the candidate on a disposable native Linux VM and use a test instance you already have permission to run. Confirm that the panel shows the JVM PID while the proxy is listening, let the server become empty, and read `memory.current`, `memory.swap.current` and, when available, `memory.zswap.current` from the process's cgroup before and after the freeze. Then join, check that the PID is unchanged, and exercise a shutdown backup and restart while the server is sleeping. Use a second server or inspect the panel's leaf to verify isolation.

Still open before treating this as general production support are live tests with representative vanilla and modded server builds, and maintainer feedback on the feature scope. Docker packaging, a dedicated administrative wake and adopting pre-existing external Blink services are separate concerns. The native integration requires one Fabricator process to own the instance and its world data.
