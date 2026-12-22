
#!/usr/bin/env python3
"""Install the ouatos ISO inside a QEMU VM, then boot the installed disk.

usage: test_vm.py ISO [--workdir DIR] [--build-dir DIR] [--unattended [--manual-partitions]] [--stick-bus usb|ide]
                  [--guest-checks] [--max-used-mib N]

Phase 1  QEMU boots the kernel + initramfs that build_iso.py put on the ISO
         (BUILD_DIR/iso/boot/{vmlinuz,initrd.img}) with
         `ouatos.text=1 console=ttyS0`, with the ISO attached as CD-ROM and an
         empty disk.  The installer's text frontend is driven over the serial
         console until it reports success.
         (The default GRUB entry starts the framebuffer GUI, which nothing can
         drive over a serial line; the live /init also prints only to tty1.)
         With --unattended nothing is driven at all, and the ISO is used the way a
         user uses it: it is copied to a "USB stick" image, an autoinstall.conf is
         put into the stick's first partition (the EFI image of the hybrid MBR),
         and the VM boots the stick with the plain default kernel options. The
         installer must find the file by itself, install without asking a single
         question, and power the VM off. --manual-partitions makes the configuration
         use `partitioning = manual` (ESP, swap, root) instead of erasing the disk.
Phase 2  The installed disk is patched so its GRUB entries log to ttyS0
         (CI only; the installer itself is not changed), then QEMU boots from
         that disk alone (UEFI firmware, real GRUB) and we wait for a
         login prompt on the serial console.
Phase 3  (only with --guest-checks) logs in as root on the serial console and
         1. reads /proc/meminfo: the whole system (MemTotal - MemAvailable)
            must use less than --max-used-mib MiB (default 500); exceeding it
            is reported as an error but does not stop the remaining checks;
         2. runs `node --version`, `pnpm --version` and `llama-server
            --version`; each must exit 0 and print a version number.
         With --unattended it also checks that the configuration was applied:
         host name, sudo group of the user, and the password hash, verbatim.
         The exit status is 1 if any check failed.  Results are also written to
         WORKDIR/guest-checks.json and, on GitHub Actions, to the job summary.

Needs root (loop-mounts the installed disk), qemu-system-x86, ovmf, Pillow.
Serial logs land in WORKDIR/{install,boot}.log; on failure the VM screen is
saved to WORKDIR/{install,boot}.png.
"""
import argparse
import base64
import codecs
import glob
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
USERNAME, USER_PW, ROOT_PW = "tester", "tester-pw-1", "root-pw-1"
HOSTNAME = "ouatos-vm"           # only set by the unattended configuration (the text run accepts the default)
CONSOLE_ARGS = "console=tty0 console=ttyS0,115200n8"   # last console= becomes /dev/console
BOOT_OK = r"(login:)|(Kernel panic[^\n]*)|(VFS: Unable to mount root[^\n]*)"
BOOT_TIMEOUT = 300
DEFAULT_MAX_USED_MIB = 500
SETTLE_SECONDS = 20          # let the boot finish before the memory is read
# (name, command, regex the output must match)
VERSION_CHECKS = [
    ("node", "node --version", r"(?m)^v\d+\.\d+\.\d+"),
    ("pnpm", "pnpm --version", r"(?m)^\d+\.\d+\.\d+"),
    ("llama-server", "llama-server --version", r"(?i)version\W{0,3}v?\d+|\d+\.\d+\.\d+"),
]

OVMF_CODE = "/usr/share/OVMF/OVMF_CODE_4M.fd"
OVMF_VARS = "/usr/share/OVMF/OVMF_VARS_4M.fd"
ANSI = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][A-Za-z0-9])|\r")
PARTIAL_ANSI = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*|[()])?$")


class Console:
    """QEMU process with the guest's serial port on stdin/stdout."""

    def __init__(self, cmd, log_path, mon=None):
        self.mon = mon
        self.log = open(log_path, "wb")
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT)
        self.q = queue.Queue()
        self.buf = ""
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        fd = self.p.stdout.fileno()
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        pending = ""
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                tail_text = pending + dec.decode(b"", final=True)
                if tail_text:
                    self.q.put(ANSI.sub("", tail_text))
                self.q.put(None)
                return
            self.log.write(chunk)
            self.log.flush()
            text = pending + dec.decode(chunk)
            m = PARTIAL_ANSI.search(text)
            if m:
                pending, text = m.group(0), text[:m.start()]
            else:
                pending = ""
            if text:
                self.q.put(ANSI.sub("", text))

    def expect(self, pattern, timeout):
        rx = re.compile(pattern)
        deadline = time.monotonic() + timeout
        while True:
            m = rx.search(self.buf)
            if m:
                self.buf = self.buf[m.end():]
                return m
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"timeout ({timeout:.0f}s) waiting for /{pattern}/")
            try:
                chunk = self.q.get(timeout=left)
            except queue.Empty:
                continue
            if chunk is None:
                raise EOFError(f"QEMU exited while waiting for /{pattern}/")
            self.buf += chunk

    def send(self, text):
        self.p.stdin.write(text.encode())
        self.p.stdin.flush()

    def screenshot(self, out_png):
        """Dump the VM screen to a PNG (debugging aid)."""
        if not self.mon or self.p.poll() is not None:
            return
        ppm = out_png[:-4] + ".ppm"
        try:
            import socket
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(5)
            s.connect(self.mon)
            s.sendall(f"screendump {ppm}\n".encode())
            time.sleep(1.5)
            s.close()
            from PIL import Image
            Image.open(ppm).save(out_png)
            os.remove(ppm)
            print(f"screenshot saved: {out_png}")
        except Exception as e:
            print(f"screenshot failed: {e}")

    def stop(self, grace=0):
        if grace and self.p.poll() is None:
            try:
                self.p.wait(grace)
            except subprocess.TimeoutExpired:
                pass
        if self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(10)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()
        self.log.close()


def qemu_cmd(firmware, disk, iso, vars_path, kvm, mon, direct=None, stick=None, stick_bus="usb"):
    cmd = ["qemu-system-x86_64", "-machine", "q35", "-m", "2048", "-smp", "2",
           "-display", "none", "-serial", "stdio",
           "-monitor", f"unix:{mon},server,nowait",
           "-no-reboot", "-nic", "user,model=virtio-net-pci,ipv6=off"]
    cmd += ["-enable-kvm", "-cpu", "host"] if kvm else ["-cpu", "max"]
    if firmware == "uefi":
        cmd += ["-drive", f"if=pflash,format=raw,readonly=on,file={OVMF_CODE}",
                "-drive", f"if=pflash,format=raw,file={vars_path}"]
    cmd += ["-drive", f"file={disk},format=raw,if=ide,index=0"]
    if iso:
        cmd += ["-drive", f"file={iso},media=cdrom,format=raw,if=ide,index=1"]
    if stick and stick_bus == "usb":     # the ISO written to a USB stick, as a user does with dd or a flashing tool
        cmd += ["-device", "qemu-xhci,id=xhci", "-drive", f"if=none,id=stick,file={stick},format=raw",
                "-device", "usb-storage,bus=xhci.0,drive=stick"]
    elif stick:
        cmd += ["-drive", f"file={stick},format=raw,if=ide,index=1"]
    if direct:
        kernel, initrd, append = direct
        cmd += ["-kernel", kernel, "-initrd", initrd, "-append", append]
    return cmd


def drive_install(con, scale=1):
    """Answer the installer's text frontend (installer/installer.py: TextFrontend)."""
    m = con.expect(r"(\d+)\) [^\n]*?/dev/((?:sd|vd|nvme)[a-z0-9]+)", 300 * scale)
    print(f"installer is up; target disk /dev/{m.group(2)} (menu entry {m.group(1)})")
    con.expect(r"Install on which disk\? \(number\): ", 30)
    con.send(m.group(1) + "\n")

    # A disk with a readable partition table gets an extra partitioning prompt.
    # A blank disk skips it, so accept either prompt as the next one.
    m = con.expect(
        r"(?P<partitioning>Partitioning: 1 = erase the disk and set up automatically, "
        r"2 = manual \(keep, resize, delete, format\) \[1\]: )|"
        r"(?P<hostname>Computer name \[[^\]\n]*\]: )",
        60 * scale
    )
    if m.group("partitioning"):
        con.send("1\n")
        con.expect(r"Computer name \[[^\]\n]*\]: ", 60 * scale)
    con.send("\n")

    for prompt, reply in [
        (r"Username: ", USERNAME + "\n"),
        (r"Root password: ", ROOT_PW + "\n"),
        (r"Confirm root password: ", ROOT_PW + "\n"),
        (r"Your name \(optional\): ", "\n"),
        (r"Password: ", USER_PW + "\n"),
        (r"Confirm password: ", USER_PW + "\n"),
        (r"Do not install non-free firmware \(not recommended\)\? \(y/n\) \[n\]: ", "\n"),
        (r"Type YES to continue: ", "YES\n"),
    ]:
        con.expect(prompt, 60 * scale)
        con.send(reply)
    m = con.expect(r"(is installed\. Remove the installation medium)|(Installation failed:[^\n]*)",
                   900 * scale)
    if m.group(2):
        raise RuntimeError(m.group(2))


def password_hash(pw):
    """SHA-512 crypt hash of pw, the form `password_hash` takes in the configuration."""
    r = subprocess.run(["openssl", "passwd", "-6", "-salt", "vmtestsalt", "-stdin"],
                       input=pw.encode(), capture_output=True, check=True)
    return r.stdout.decode().strip()


def unattended_config(user_hash, manual=False):
    """The configuration the unattended run installs from (docs: AUTOINSTALL.md)."""
    layout = ["partitioning = manual", "partition = new fat32 /boot/efi 512M", "partition = new swap - 512M",
              "partition = new ext4 / rest"] if manual else ["swap = none"]
    return "\n".join([
        "# written by test_vm.py --unattended",
        "disk = auto",
        f"hostname = {HOSTNAME}",
        f"username = {USERNAME}",
        "fullname = VM Tester",
        f"password_hash = {user_hash}",       # the user: a hash ...
        f"root_password = {ROOT_PW}",         # ... and root: plain text, so both paths are used
        *layout,
        "finish = poweroff",
    ]) + "\n"


def drive_unattended(con, scale=1):
    """Wait for the unattended installer (installer/autoinstall.py). It must never ask a question."""
    m = con.expect(r"(Unattended installation finished: [^\n]*)|(Installation failed:[^\n]*)|"
                   r"(Unattended installation not started[^\n]*)|(Install on which disk\? \(number\))",
                   1200 * scale)
    if m.group(4):
        raise RuntimeError("the installer asked a question: it did not start in unattended mode")
    if m.group(2) or m.group(3):
        raise RuntimeError(m.group(2) or m.group(3))
    print(m.group(1))


def patch_installed_disk(disk):
    """Make the installed GRUB entries log to the serial port (CI only)."""
    loop = subprocess.check_output(["losetup", "-P", "--find", "--show", disk], text=True).strip()
    mnt = tempfile.mkdtemp(prefix="vmroot-")
    mounted = False
    try:
        subprocess.run(["udevadm", "settle", "--timeout=10"], check=False)
        root = None
        for _ in range(20):
            for part in sorted(glob.glob(loop + "p*")):
                fs = subprocess.run(["blkid", "-o", "value", "-s", "TYPE", part],
                                    capture_output=True, text=True).stdout.strip()
                if fs == "ext4":
                    root = part
                    break
            if root:
                break
            time.sleep(0.5)
        if not root:
            raise RuntimeError(f"no ext4 root partition found on {loop}")
        subprocess.check_call(["mount", root, mnt])
        mounted = True
        cfg_path = os.path.join(mnt, "boot/grub/grub.cfg")
        text = open(cfg_path).read()
        n = [0]

        def fix(m):
            n[0] += 1
            return re.sub(r"\s+quiet\b", "", m.group(1)).rstrip() + " " + CONSOLE_ARGS

        new = re.sub(r"^(\s*linux(?:efi)?\s.*)$", fix, text, flags=re.M)
        if not n[0]:
            raise RuntimeError("no linux line found in the installed grub.cfg")
        open(cfg_path, "w").write(new)
        print(f"patched {n[0]} linux line(s) in the installed grub.cfg")
    finally:
        if mounted:
            subprocess.run(["umount", mnt], check=False)
        subprocess.run(["losetup", "-d", loop], check=False)
        shutil.rmtree(mnt, ignore_errors=True)


def annotate(level, title, message):
    """Print an error/warning; GitHub Actions turns the ::error:: form into an annotation."""
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::{level} title={title}::{message}")
    else:
        print(f"{level.upper()}: {title}: {message}")


def guest_run(con, cmd, timeout):
    """Run a possibly multi-line Bash script in the guest over the serial console.

    The script is base64-encoded on the host and decoded by the guest.  This
    keeps newlines, quotes, semicolons and shell continuations out of the
    interactive shell's input parser.  A unique end marker carries Bash's
    exit status back to the host.
    """
    tag = uuid.uuid4().hex[:8]
    payload = base64.b64encode(cmd.encode("utf-8")).decode("ascii")

    # Send one physical line to the interactive login shell.  The decoded
    # script runs in a child Bash; its status is captured by the parent shell.
    command = (
        f"printf 'S_{tag}\\n'; "
        f"printf '%s' '{payload}' | base64 -d | bash; "
        f"rc=$?; printf '\\nE_{tag}_%s\\n' \"$rc\"\n"
    )
    con.send(command)
    con.expect(rf"S_{tag}\n", timeout)
    m = con.expect(rf"E_{tag}_(\d+)\n", timeout)
    output = ANSI.sub("", m.string[:m.start()]).strip()
    return int(m.group(1)), output


def guest_login(con, scale):
    con.send("root\n")
    con.expect(r"Password: ", 60 * scale)
    con.send(ROOT_PW + "\n")
    con.expect(r"root@[^\n]*# ", 60 * scale)

    # These settings must belong to the interactive login shell (not the
    # child Bash used by guest_run).  stty -echo also prevents command echo
    # from contaminating the serial output and marker matching.
    con.send("stty -echo; export NO_COLOR=1 COREPACK_ENABLE_DOWNLOAD_PROMPT=0\n")
    con.expect(r"root@[^\n]*# ", 60 * scale)


def guest_checks(con, args, scale, workdir):
    """Memory budget + tool versions inside the installed system.  Returns True when everything passed."""
    ok = True
    rows = []
    try:
        guest_login(con, scale)
        guest_run(con, f"sleep {SETTLE_SECONDS}", (SETTLE_SECONDS + 60) * scale)

        # ---- memory: read straight from /proc/meminfo
        rc, out = guest_run(con, "cat /proc/meminfo", 60 * scale)
        mem = {m.group(1): int(m.group(2)) for m in re.finditer(r"(?m)^(\w+):\s+(\d+) kB", out)}
        if rc != 0 or "MemTotal" not in mem or "MemAvailable" not in mem:
            raise RuntimeError(f"could not read /proc/meminfo (exit {rc}): {out[:200]!r}")
        used_mib = (mem["MemTotal"] - mem["MemAvailable"]) / 1024
        print("memory (/proc/meminfo): " + ", ".join(
            f"{k} {mem[k] / 1024:.0f} MiB" for k in ("MemTotal", "MemFree", "MemAvailable", "Buffers", "Cached", "Shmem", "SReclaimable") if k in mem))
        verdict = used_mib < args.max_used_mib
        print(f"memory used by the whole system: {used_mib:.0f} MiB (MemTotal - MemAvailable), limit {args.max_used_mib} MiB: "
              + ("OK" if verdict else "EXCEEDED"))
        rows.append({"check": "memory", "value": f"{used_mib:.0f} MiB (limit {args.max_used_mib} MiB)", "ok": verdict})
        if not verdict:
            ok = False
            annotate("error", "Memory budget exceeded",
                     f"the installed system uses {used_mib:.0f} MiB, the limit is {args.max_used_mib} MiB; continuing with the remaining checks")

        # ---- the unattended configuration must have been applied
        if args.unattended:
            for name, cmd, pattern in (
                    ("hostname", "hostname", r"(?m)^%s$" % re.escape(HOSTNAME)),
                    ("sudo group", f"id -nG {USERNAME}", r"(?m)(^|\s)sudo(\s|$)"),
                    ("password hash", f"getent shadow {USERNAME} | cut -d: -f2", r"(?m)^%s$" % re.escape(args.user_hash))):
                rc, out = guest_run(con, cmd, 60 * scale)
                good = rc == 0 and re.search(pattern, out) is not None
                shown = out.splitlines()[0] if out else "(no output)"
                print(f"unattended config: {name}: {shown}: " + ("OK" if good else "WRONG"))
                rows.append({"check": f"config: {name}", "value": shown, "ok": good})
                if not good:
                    ok = False
                    annotate("error", f"Unattended configuration not applied: {name}", f"`{cmd}` printed {out!r}")
            if args.manual_partitions:
                for name, cmd, pattern in (
                        ("EFI partition is partition 1", "findmnt -n -o SOURCE /boot/efi", r"(?m)^/dev/\S*1$"),
                        ("swap partition is active", "cat /proc/swaps", r"(?m)^/dev/\S*2\s"),
                        ("root is partition 3", "findmnt -n -o SOURCE /", r"(?m)^/dev/\S*3$")):
                    rc, out = guest_run(con, cmd, 60 * scale)
                    good = rc == 0 and re.search(pattern, out) is not None
                    shown = out.splitlines()[-1] if out else "(no output)"
                    print(f"manual partitioning: {name}: {shown}: " + ("OK" if good else "WRONG"))
                    rows.append({"check": f"partitions: {name}", "value": shown, "ok": good})
                    if not good:
                        ok = False
                        annotate("error", f"Manual partitioning not applied: {name}", f"`{cmd}` printed {out!r}")

        # ---- let NetworkManager obtain DNS from the active connection's DHCP lease
        # QEMU user networking supplies DHCP and a DNS forwarder (normally 10.0.2.3).
        # Clear any hard-coded DNS servers so the guest uses the DNS servers advertised
        # by DHCP instead of relying on public resolvers being reachable from the VM.
        network_setup = r"""nm-online -q -t 30 || true
for dev in $(nmcli -t -f DEVICE,TYPE,STATE device status | awk -F: '$2 == "ethernet" && $3 == "connected" {print $1}'); do
    conn="$(nmcli -g GENERAL.CONNECTION device show "$dev" 2>/dev/null || true)"
    [ -n "$conn" ] && [ "$conn" != "--" ] || continue
    echo "Configuring DHCP DNS on $dev ($conn)"
    nmcli connection modify "$conn" \
        ipv4.method auto ipv4.ignore-auto-dns no ipv4.dns "" \
        ipv6.method auto ipv6.ignore-auto-dns no ipv6.dns ""
    nmcli connection down "$conn" || true
    nmcli connection up "$conn" ifname "$dev"
done
nm-online -q -t 30
 echo '=== NetworkManager DNS ==='
nmcli -f GENERAL.DEVICE,GENERAL.STATE,GENERAL.CONNECTION,IP4.DNS,IP6.DNS device show
 echo '=== resolver ==='
cat /etc/resolv.conf
 echo '=== DNS lookup ==='
getent ahostsv4 registry.npmjs.org
"""
        net_rc, net_diag = guest_run(con, network_setup, 120 * scale)
        print(f"NetworkManager DHCP/DNS setup exited {net_rc}:\n{net_diag}")
        if net_rc != 0:
            _, diag = guest_run(con, "ip -br addr; ip route; cat /etc/resolv.conf; nmcli -f GENERAL,IP4,IP6 device show", 60 * scale)
            print(f"network diagnostics:\n{diag}")

        # ---- tool versions
        for name, cmd, pattern in VERSION_CHECKS:
            rc, out = guest_run(con, cmd, 300 * scale)
            good = rc == 0 and re.search(pattern, out) is not None
            shown = out.splitlines()[0] if out else "(no output)"
            print(f"$ {cmd}  ->  exit {rc}: {shown}")
            row = {"check": cmd, "value": shown if good else f"exit {rc}: {shown}", "ok": good}
            if not good and out:
                row["detail"] = out
            rows.append(row)
            if not good:
                ok = False
                print(f"--- full output of `{cmd}` ---\n{out}")
                if net_rc == 0:
                    _, diag = guest_run(con, "ip -br addr; ip route; cat /etc/resolv.conf; nmcli -f GENERAL,IP4,IP6 device show", 60 * scale)
                    print(f"--- network diagnostics ---\n{diag}")
                annotate("error", f"{name} version check failed", f"`{cmd}` exited {rc} without a version number: {out!r}")

        # ---- clean Corepack cache
        rc, out = guest_run(con, "corepack cache clean", 300 * scale)
        good = rc == 0
        print(f"$ corepack cache clean  ->  exit {rc}: {out or ('OK' if good else 'FAILED')}")
        rows.append({
            "check": "corepack cache clean",
            "value": out or ("OK" if good else f"exit {rc}"),
            "ok": good
        })
        if not good:
            ok = False
            annotate("error", "Corepack cache cleanup failed",
                     f"`corepack cache clean` exited {rc}: {out[:200]!r}")
    except (TimeoutError, EOFError, RuntimeError) as e:
        ok = False
        rows.append({"check": "guest session", "value": str(e), "ok": False})
        annotate("error", "Guest checks aborted", str(e))
        print(f"--- last serial output ---\n{tail(os.path.join(workdir, 'boot.log'))}")
        con.screenshot(os.path.join(workdir, "boot.png"))

    with open(os.path.join(workdir, "guest-checks.json"), "w") as f:
        json.dump(rows, f, indent=2)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("### Installed system checks (QEMU)\n\n| check | result | |\n|---|---|---|\n")
            for r in rows:
                cell = re.sub(r"\s+", " ", str(r["value"])).strip().replace("|", "\\|")
                f.write(f"| `{r['check']}` | {cell} | {'✅' if r['ok'] else '❌'} |\n")
            for r in rows:
                if "detail" in r:
                    f.write(f"\n<details>\n<summary><code>{r['check']}</code> output</summary>\n\n````text\n{r['detail']}\n````\n\n</details>\n")
    return ok
    


def tail(path, n=40):
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-n:])
    except OSError:
        return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("iso")
    ap.add_argument("--workdir", default="/tmp/vmtest")
    ap.add_argument("--build-dir", default="/tmp/ouatos-build",
                    help="build_iso.py work dir (holds iso/boot/vmlinuz and initrd.img)")
    ap.add_argument("--disk-size-gb", type=int, default=8)
    ap.add_argument("--unattended", action="store_true",
                    help="boot a USB stick image that has autoinstall.conf in its EFI partition and install without "
                         "answering anything (needs openssl; see AUTOINSTALL.md)")
    ap.add_argument("--manual-partitions", action="store_true",
                    help="with --unattended: partitioning = manual (EFI 512M, swap 512M, ext4 root = the rest)")
    ap.add_argument("--stick-bus", choices=("usb", "ide"), default="usb",
                    help="with --unattended: how the stick image is attached (default usb: xhci + usb-storage)")
    ap.add_argument("--guest-checks", action="store_true",
                    help="after booting the installed system: memory budget and node/pnpm/llama-server versions")
    ap.add_argument("--max-used-mib", type=int, default=DEFAULT_MAX_USED_MIB,
                    help="memory budget for --guest-checks (default: %(default)s)")
    args = ap.parse_args()

    kernel = os.path.join(args.build_dir, "iso/boot/vmlinuz")
    initrd = os.path.join(args.build_dir, "iso/boot/initrd.img")
    for f in (kernel, initrd):
        if not os.path.exists(f):
            print(f"missing {f} (run build_iso.py first, or pass --build-dir)")
            return 1

    os.makedirs(args.workdir, exist_ok=True)
    disk = os.path.join(args.workdir, "disk.img")
    vars_path = os.path.join(args.workdir, "OVMF_VARS.fd")
    mon = os.path.join(args.workdir, "mon.sock")
    install_log = os.path.join(args.workdir, "install.log")
    boot_log = os.path.join(args.workdir, "boot.log")

    args.stick = args.user_hash = None
    if args.unattended:
        import fatadd                       # tests/fatadd.py: puts a file into the stick's EFI partition, as a file manager would
        args.user_hash = password_hash(USER_PW)
        args.stick = os.path.join(args.workdir, "stick.img")
        shutil.copyfile(args.iso, args.stick)
        fatadd.add_file_to_esp(args.stick, "autoinstall.conf",
                               unattended_config(args.user_hash, args.manual_partitions).encode())
        print(f"USB stick image with autoinstall.conf in its EFI partition: {args.stick}")

    with open(disk, "wb") as f:
        f.truncate(args.disk_size_gb << 30)
    shutil.copy(OVMF_VARS, vars_path)

    kvm = os.access("/dev/kvm", os.R_OK | os.W_OK)
    scale = 1 if kvm else 5
    print(f"[uefi] KVM {'on' if kvm else 'OFF (TCG, timeouts x5)'}")
    try:
        return run(args, disk, vars_path, mon, install_log, boot_log, kernel, initrd, kvm, scale)
    finally:
        for leftover in (disk, args.stick):
            try:
                os.remove(leftover)
            except (OSError, TypeError):
                pass


def run(args, disk, vars_path, mon, install_log, boot_log, kernel, initrd, kvm, scale):
    fw = "uefi"

    # ---- phase 1: install (text frontend over serial)
    print(f"[{fw}] phase 1: install" + (" (unattended)" if args.unattended else ""))
    # unattended: the default kernel options, as the default boot entry has them; the installer finds autoinstall.conf itself
    append = f"quiet loglevel=3 {'' if args.unattended else 'ouatos.text=1'} {CONSOLE_ARGS}"
    if os.path.exists(mon):
        os.unlink(mon)
    cmd = qemu_cmd(fw, disk, None if args.unattended else args.iso, vars_path, kvm, mon, (kernel, initrd, append),
                   args.stick, args.stick_bus)
    con = Console(cmd, install_log, mon)
    try:
        (drive_unattended if args.unattended else drive_install)(con, scale)
    except (TimeoutError, EOFError, RuntimeError) as e:
        print(f"FAIL install: {e}\n--- last serial output ---\n{tail(install_log)}")
        con.screenshot(os.path.join(args.workdir, "install.png"))
        con.stop()
        return 1
    con.stop(grace=60)       # the installer reboots (unattended: powers off); -no-reboot makes QEMU exit

    with open(disk, "rb") as f:
        sig = f.read(512)[510:512]
    if sig != b"\x55\xaa":
        print("FAIL install: disk has no MBR/protective-MBR signature after install")
        return 1

    # ---- phase 2: boot the installed system alone
    try:
        patch_installed_disk(disk)
    except Exception as e:
        print(f"FAIL: could not prepare the installed disk: {e}")
        return 1
    print(f"[{fw}] phase 2: boot installed disk")
    if os.path.exists(mon):
        os.unlink(mon)
    con = Console(qemu_cmd(fw, disk, None, vars_path, kvm, mon), boot_log, mon)
    try:
        m = con.expect(BOOT_OK, BOOT_TIMEOUT * scale)
        if m.group(2) or m.group(3):
            raise RuntimeError(m.group(2) or m.group(3))
    except (TimeoutError, EOFError, RuntimeError) as e:
        print(f"FAIL boot: {e}\n--- last serial output ---\n{tail(boot_log)}")
        con.screenshot(os.path.join(args.workdir, "boot.png"))
        con.stop()
        return 1
    print(f"[{fw}] installed system booted to a login prompt")
    if not args.guest_checks:
        con.stop()
        print(f"[{fw}] OK")
        return 0
    print(f"[{fw}] phase 3: checks inside the installed system")
    passed = guest_checks(con, args, scale, args.workdir)
    con.stop()
    print(f"[{fw}] " + ("OK: all guest checks passed" if passed else "FAIL: some guest checks failed (see above)"))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
