# Running the simulator on Apple Silicon

This experimental runtime uses Apple container for the services and kiac
for the Kubernetes nodes. Docker Compose stays the default. Set
`SIM_RUNTIME=kiac` in every terminal that controls the Apple stack, even
when Docker or OrbStack is running.

## Before you start

Use an Apple Silicon Mac with macOS 26 or later, Apple container,
kiac, kubectl, jq, curl, ssh-keygen and Python 3.9 or later. The initial
development versions were container 1.7.1 and kiac 0.13.0. Allow roughly
12 GiB of free memory for CKAD, more for CKA and its auxiliary clusters,
and at least 25 GiB of disk for a first run. These are planning estimates.

Keep one checkout per running stack. The simulator records the checkout
path and VM creation dates in `.sim-kiac/`. Moving this directory or using
a second checkout with the same service names can prevent startup.
Finish any existing attempt and stop other simulators using the same
ports first. Leave unrelated containers and clusters alone.

## Test the bridge and runtime

From the repository root, run the first two checks before starting the stack.
The first uses local stubs. The second starts an isolated bridge and checks
that a container on the default network gets no HTTP response.

```bash
export SIM_RUNTIME=kiac
container system start
./sim doctor
bash tests/check-kiac.sh
bash tests/check-kiac-mac.sh
./sim up cka --build
./sim status
bash tests/check-kiac-runtime-mac.sh
```

If the container service is running, skip the start command. The first
build downloads the service images and Kubernetes tools. Open
<http://localhost:8080> once the launcher reports ready. Start a practice
attempt and check that the desktop opens. A second terminal can run
`SIM_RUNTIME=kiac ./sim ssh instance-1`. In that shell, use
`kubectl get nodes` and `ssh cka-worker1 hostname` to verify the exam path.

### Check the join exercise

CKA draws questions from a pool. Loading the bank alone does not guarantee
that question 29 has been seeded. When the join exercise is active, run
the following on the Mac.

```bash
bash tests/check-kiac-runtime-mac.sh --require-join
```

The helper should list two machines and reach both SSH ports. The API
should initially show just the control plane. Setup deliberately detaches
the worker. After you solve the exercise, the worker should also appear
as Ready. The candidate can reach the control plane with
`ssh cka-aux-join` and the second machine with `ssh cka-aux-join-worker`.

| Machine | Apple container name | SSH port on the helper |
|---|---|---|
| Control plane | `kiac-aux-join-control-plane` | 2215 |
| Worker | `kiac-aux-join-worker-1` | 2216 |

The checks never create an exam attempt, reset a cluster or print a token.
When sharing output, omit kubeconfig contents, credentials and private keys.

## Stop and resume

Finish the attempt, then run `./sim down` with the same runtime selected.
This stops the simulator services and bridge. The kiac nodes and volumes
survive. Check `kiac get clusters` if you need to account for VM memory.
Resume with `./sim up`. To rebuild after code changes, stop the stack first
and use `./sim up --build`. Use Git to update this checkout.

`./sim reset` replaces the current exam environment. `./sim purge`
removes managed services, clusters and volumes while keeping attempt
history. `./sim purge --all` removes that history too. None of these
commands is needed for verification.

## How setup reaches the Mac

The conductor talks to the host bridge over the host-only control network.
The setup helper translates the bank's kind and Docker commands into
restricted requests. For example, when a bank needs an extra cluster,
the bridge validates its name and worker count and runs the fixed
`scripts/kiac-aux-create.sh` script on the Mac. It checks the resulting
VM inventory before publishing DNS and SSH mappings.

The helper has a separate credential. See the
[bridge security model](../SECURITY.md#kiac-host-bridge) before changing
networks, mounts or host binding. The UI uses `SIM_PORT` (default 8080).
The ingress and NodePort forwards use 8081, 8443 and 30080–30082.
Leave `SIM_BIND` at its loopback default for local use.

For startup failures check `.sim-kiac/logs/bridge.log`,
`.sim-kiac/logs/bootstrap.log` and `./sim logs k8s-env`. A failed
ownership check means a resource is unlabelled, was replaced or belongs
to another checkout. Inspect it before changing anything.
