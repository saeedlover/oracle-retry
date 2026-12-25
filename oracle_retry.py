#!/usr/bin/env python3
"""
Oracle Always Free Ampere A1 auto-retry (portable version).

- Shape: VM.Standard.A1.Flex ONLY (Always Free)
- Sizes, in order: 2 OCPU/12 GB (100 GB boot), 1 OCPU/6 GB (50 GB),
  1 OCPU/4 GB (50 GB), each across all availability domains.
- Never a paid shape, extra block volume, or backup.
- Checks for an existing instance first — never creates a duplicate.
- 429 (rate limit): stops that round, does not hammer.
- Timeout: stops that round; next round re-checks first.

Setup:
  pip install oci
  Fill config.py (copy from config.example.py) OR set environment variables.
  Put your OCI API private key file next to this script (never share it).

Run one round:      python3 oracle_retry.py
Run forever (5 min): python3 oracle_retry.py --loop
"""
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
DONE = BASE / "INSTANCE_CREATED"
LOG = BASE / "retry.log"

# ---- Config: environment variables win, else config.py ----
try:
    import config as _cfg
except ImportError:
    _cfg = None


def cfg(name, default=""):
    return os.environ.get(name) or getattr(_cfg, name, default) or default


TENANCY_OCID = cfg("OCI_TENANCY_OCID")
USER_OCID = cfg("OCI_USER_OCID")
FINGERPRINT = cfg("OCI_FINGERPRINT")
REGION = cfg("OCI_REGION", "us-chicago-1")
KEY_FILE = cfg("OCI_KEY_FILE", str(BASE / "oci_api_key.pem"))
COMPARTMENT_OCID = cfg("OCI_COMPARTMENT_OCID") or TENANCY_OCID
SUBNET_OCID = cfg("OCI_SUBNET_OCID")
IMAGE_OCID = cfg("OCI_IMAGE_OCID")
SSH_PUBLIC_KEY = cfg("SSH_PUBLIC_KEY")
ADS = [a.strip() for a in cfg("OCI_ADS").split(",") if a.strip()]

SHAPE = "VM.Standard.A1.Flex"
NAME = "hestia-server"
AMD_SHAPE = "VM.Standard.E2.1.Micro"
AMD_NAME = "amd-server"
AMD_DONE = BASE / "AMD_CREATED"
SIZES = [(2, 12, 100), (1, 6, 50), (1, 4, 50)]  # (ocpus, memory_gb, boot_gb)
ROUND_WAIT_SECONDS = 300      # 5 minutes between rounds in --loop mode
ATTEMPT_SPACING_SECONDS = 30  # polite gap between attempts


def log(msg):
    line = f"{datetime.now(timezone.utc).isoformat()} {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def check_config():
    missing = [n for n, v in [
        ("OCI_TENANCY_OCID", TENANCY_OCID), ("OCI_USER_OCID", USER_OCID),
        ("OCI_FINGERPRINT", FINGERPRINT), ("OCI_SUBNET_OCID", SUBNET_OCID),
        ("OCI_IMAGE_OCID", IMAGE_OCID), ("SSH_PUBLIC_KEY", SSH_PUBLIC_KEY),
        ("OCI_ADS", ADS),
    ] if not v]
    if missing:
        log(f"CONFIG MISSING: {', '.join(missing)} — fill config.py first.")
        return False
    if not Path(KEY_FILE).exists():
        log(f"CONFIG MISSING: API private key file not found: {KEY_FILE}")
        return False
    return True


def make_client():
    import oci
    config = {
        "user": USER_OCID,
        "key_file": KEY_FILE,
        "fingerprint": FINGERPRINT,
        "tenancy": TENANCY_OCID,
        "region": REGION,
    }
    return oci, oci.core.ComputeClient(config)


def existing_instance(oci, client, name=NAME):
    """Instance dict if it exists, None if not, False if unverifiable."""
    try:
        resp = client.list_instances(
            compartment_id=COMPARTMENT_OCID, display_name=name)
        live = [i for i in resp.data if i.lifecycle_state in
                ("PROVISIONING", "RUNNING", "STARTING", "STOPPING", "STOPPED")]
        return live[0] if live else None
    except Exception as e:
        log(f"WARN list-instances failed: {e} — not launching this round.")
        return False


def public_ip(client, instance_id):
    try:
        vnics = client.list_vnic_attachments(
            compartment_id=COMPARTMENT_OCID, instance_id=instance_id).data
        if not vnics:
            return None
        import oci
        net = oci.core.VirtualNetworkClient(client.base_client.config)
        return net.get_vnic(vnics[0].vnic_id).data.public_ip
    except Exception:
        return None


def amd_image_id(client):
    """Latest x86_64 Canonical Ubuntu 24.04 image compatible with micro."""
    try:
        imgs = client.list_images(
            compartment_id=COMPARTMENT_OCID, operating_system="Canonical Ubuntu",
            operating_system_version="24.04", shape=AMD_SHAPE).data
        imgs = [i for i in imgs if "aarch64" not in (i.display_name or "")]
        if not imgs:
            return None
        imgs.sort(key=lambda i: i.time_created, reverse=True)
        return imgs[0].id
    except Exception as e:
        log(f"WARN amd image lookup failed: {e}")
        return None


def try_amd(oci, client):
    """One AMD micro attempt in AD-2 only. Returns 0 ok, 2 fatal."""
    if AMD_DONE.exists():
        return 0
    ex = existing_instance(oci, client, AMD_NAME)
    if ex is False:
        return 0
    if ex:
        ip = public_ip(client, ex.id)
        AMD_DONE.write_text(f"instance_id={ex.id}\npublic_ip={ip}\nshape={ex.shape}\n")
        log(f"AMD instance already exists: {ex.id} public_ip={ip} — A1 hunt continues.")
        return 0
    ad = ADS[1] if len(ADS) > 1 else ADS[0]
    image_id = amd_image_id(client)
    if not image_id:
        log("AMD: no x86 Ubuntu 24.04 image found this round.")
        return 0
    log(f"Attempt AMD: {AMD_SHAPE} 1 GB, boot 50 GB, {ad}")
    details = oci.core.models.LaunchInstanceDetails(
        availability_domain=ad,
        compartment_id=COMPARTMENT_OCID,
        display_name=AMD_NAME,
        shape=AMD_SHAPE,
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image_id, boot_volume_size_in_gbs=50),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=SUBNET_OCID, assign_public_ip=True),
        metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
    )
    try:
        inst = client.launch_instance(details).data
        ip = None
        for _ in range(12):
            ip = public_ip(client, inst.id)
            if ip:
                break
            time.sleep(10)
        AMD_DONE.write_text(
            f"instance_id={inst.id}\npublic_ip={ip}\nshape={AMD_SHAPE}\n"
            f"memory_gb=1\nboot_volume_gb=50\navailability_domain={ad}\n")
        log(f"SUCCESS AMD: instance created {inst.id} public_ip={ip} in {ad}. A1 hunt continues.")
        return 0
    except oci.exceptions.ServiceError as e:
        msg = f"{e.code}: {e.message}"
        low = msg.lower()
        if e.status == 429 or "toomanyrequests" in low:
            log(f"AMD 429 rate limit: {msg} Backing off this round.")
            return 0
        if "out of capacity" in low or "out of host capacity" in low or "limit" in low:
            log(f"AMD not available this round: {msg}")
            return 0
        log(f"AMD error (non-fatal, A1 hunt unaffected): {msg}")
        return 0
    except Exception as e:
        log(f"AMD timeout/network error: {e} Stopping this round only.")
        return 0


def one_round():
    if DONE.exists():
        log("INSTANCE_CREATED already exists — nothing to do.")
        return 0
    if not check_config():
        return 2
    oci, client = make_client()

    ex = existing_instance(oci, client)
    if ex is False:
        log("Could not verify existing instance — stopping this round only.")
        return 0
    if ex:
        ip = public_ip(client, ex.id)
        DONE.write_text(f"instance_id={ex.id}\npublic_ip={ip}\nshape={ex.shape}\n")
        log(f"Instance already exists: {ex.id} public_ip={ip} — no duplicate.")
        return 0

    for ocpus, mem, boot_gb in SIZES:
        for ad in ADS:
            log(f"Attempt: {ocpus} OCPU / {mem} GB, boot {boot_gb} GB, {ad}")
            details = oci.core.models.LaunchInstanceDetails(
                availability_domain=ad,
                compartment_id=COMPARTMENT_OCID,
                display_name=NAME,
                shape=SHAPE,
                shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                    ocpus=float(ocpus), memory_in_gbs=float(mem)),
                source_details=oci.core.models.InstanceSourceViaImageDetails(
                    image_id=IMAGE_OCID, boot_volume_size_in_gbs=boot_gb),
                create_vnic_details=oci.core.models.CreateVnicDetails(
                    subnet_id=SUBNET_OCID, assign_public_ip=True),
                metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
            )
            try:
                resp = client.launch_instance(details)
                inst = resp.data
                ip = None
                for _ in range(12):
                    ip = public_ip(client, inst.id)
                    if ip:
                        break
                    time.sleep(10)
                DONE.write_text(
                    f"instance_id={inst.id}\npublic_ip={ip}\nshape={SHAPE}\n"
                    f"ocpus={ocpus}\nmemory_gb={mem}\nboot_volume_gb={boot_gb}\n"
                    f"availability_domain={ad}\n")
                log(f"SUCCESS: instance created {inst.id} public_ip={ip} "
                    f"({ocpus} OCPU / {mem} GB in {ad}).")
                return 0
            except oci.exceptions.ServiceError as e:
                msg = f"{e.code}: {e.message}"
                low = msg.lower()
                if e.status == 429 or "toomanyrequests" in low:
                    log(f"429 rate limit in {ad} ({ocpus}/{mem}): {msg} "
                        "Backing off — stopping this round, retry next round.")
                    return 0
                if "out of capacity" in low or "out of host capacity" in low:
                    log(f"Out of capacity in {ad} ({ocpus}/{mem}): {msg}")
                    time.sleep(ATTEMPT_SPACING_SECONDS)
                    continue
                log(f"FATAL non-retryable error in {ad} ({ocpus}/{mem}): {msg}")
                return 2
            except Exception as e:
                # Timeout / network: launch may have reached Oracle.
                # Stop this round; next round re-checks before launching.
                log(f"TIMEOUT/network error in {ad} ({ocpus}/{mem}): {e} "
                    "Stopping this round only.")
                return 0
    log("All A1 ADs/sizes out of capacity this round.")
    time.sleep(ATTEMPT_SPACING_SECONDS)
    return try_amd(oci, client)


def main():
    if "--loop" in sys.argv:
        while not DONE.exists():
            rc = one_round()
            if rc == 2:
                log("Fatal/config error — loop stopped. Fix and restart.")
                return 2
            if DONE.exists():
                break
            log(f"Waiting {ROUND_WAIT_SECONDS}s for next round...")
            time.sleep(ROUND_WAIT_SECONDS)
        log("Done — instance exists, loop finished.")
        return 0
    return one_round()


if __name__ == "__main__":
    sys.exit(main())
