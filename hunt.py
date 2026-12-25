#!/usr/bin/env python3
"""Oracle Always Free capacity hunt for Nebula's Chicago account.

Runs on Nebula's own GitHub. The OCI private key never leaves her side:
the workflow writes it from her GitHub secret at run time.

Targets (Always Free only, no Pay As You Go):
  - VM.Standard.A1.Flex  2 OCPU/12 GB, then 1/6, then 1/4, boot 100 GB
  - VM.Standard.E2.1.Micro (AMD 1 GB), boot 50 GB
Storage plan: 100 + 50 = 150 GB, inside the 200 GB free limit.

Pace lessons from Ayan's hunt:
  - Trying every 2 minutes triggered Oracle 429 rate limits, so some
    tries never actually checked capacity. This script spaces launch
    tries 60 seconds apart, caps one run at 6 launch tries, and stops
    the whole round immediately on a 429.
  - Only one hunt may run at a time (the workflow uses a concurrency
    group). An old retry running alongside is what caused a 429 before.

Environment (set as GitHub secrets/variables on Nebula's side):
  OCI_USER_OCID, OCI_FINGERPRINT, OCI_TENANCY_OCID, OCI_REGION
  OCI_PRIVATE_KEY_FILE  path the workflow wrote the key to
  SSH_PUBLIC_KEY        public key only, never a private key
  SUBNET_ID             optional; first public subnet is used if unset
  COMPARTMENT_ID        optional; defaults to the tenancy
"""
import datetime
import os
import sys
import time

import oci

REGION = os.environ.get("OCI_REGION", "us-chicago-1")
SLEEP_BETWEEN_TRIES = 60          # seconds; do not lower this
MAX_TRIES_PER_RUN = 6             # launch attempts per GitHub run
A1_SIZES = [(2, 12), (1, 6), (1, 4)]
A1_BOOT_GB = 100
AMD_BOOT_GB = 50
ACTIVE_STATES = ("PROVISIONING", "STARTING", "RUNNING")


def log(msg):
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    print(f"{ts} {msg}", flush=True)


def build_config():
    return {
        "user": os.environ["OCI_USER_OCID"],
        "fingerprint": os.environ["OCI_FINGERPRINT"],
        "tenancy": os.environ["OCI_TENANCY_OCID"],
        "region": REGION,
        "key_file": os.environ["OCI_PRIVATE_KEY_FILE"],
    }


def existing_families(compute, compartment):
    """Return {'A1': name, 'AMD': name} for instances already created.

    This is the stop-on-success guard: once a family exists, the hunt
    never tries to create it again, so no duplicate server can appear
    even if the workflow keeps running.
    """
    found = {}
    for inst in compute.list_instances(compartment_id=compartment).data:
        if inst.lifecycle_state not in ACTIVE_STATES:
            continue
        if inst.shape == "VM.Standard.A1.Flex":
            found["A1"] = inst.display_name
        elif inst.shape == "VM.Standard.E2.1.Micro":
            found["AMD"] = inst.display_name
    return found


def pick_subnet(net, compartment):
    subnet_id = os.environ.get("SUBNET_ID")
    if subnet_id:
        return subnet_id
    for subnet in net.list_subnets(compartment_id=compartment).data:
        if not subnet.prohibit_public_ip_on_vnic:
            log(f"using public subnet {subnet.display_name}")
            return subnet.id
    raise SystemExit("No public subnet found; set SUBNET_ID.")


def pick_image(compute, compartment, shape):
    images = compute.list_images(
        compartment_id=compartment,
        shape=shape,
        operating_system="Canonical Ubuntu",
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    for image in images:
        if "24.04" in image.display_name and "Minimal" not in image.display_name:
            return image.id
    raise SystemExit(f"No Ubuntu 24.04 image found for {shape}.")


def try_launch(compute, compartment, ad, shape, ocpus, mem, boot_gb,
               image_id, subnet_id, ssh_pub, name):
    """One launch attempt. Returns 'success', 'capacity', 'ratelimit',
    'limit' or 'fatal'."""
    details = oci.core.models.LaunchInstanceDetails(
        compartment_id=compartment,
        availability_domain=ad,
        display_name=name,
        shape=shape,
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image_id, boot_volume_size_in_gbs=boot_gb),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id, assign_public_ip=True),
        metadata={"ssh_authorized_keys": ssh_pub},
    )
    if shape == "VM.Standard.A1.Flex":
        details.shape_config = oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=ocpus, memory_in_gbs=mem)
    label = f"{shape} {ocpus}/{mem} {ad}"
    try:
        resp = compute.launch_instance(details)
        log(f"SUCCESS {label} created: {resp.data.id}")
        return "success"
    except oci.exceptions.ServiceError as e:
        message = (e.message or "")[:160]
        log(f"{label} failed {e.status} {e.code} {message}")
        if e.status == 429 or e.code == "TooManyRequests":
            return "ratelimit"
        if "Out of host capacity" in message or e.code == "InternalError":
            return "capacity"
        if e.code in ("LimitExceeded", "QuotaExceeded") or (e.status == 404 and shape == "VM.Standard.E2.1.Micro"):
            return "limit"
        if e.status in (400, 401, 403, 404):
            return "fatal"
        return "capacity"


def main():
    cfg = build_config()
    compartment = os.environ.get("COMPARTMENT_ID", cfg["tenancy"])
    ssh_pub = os.environ["SSH_PUBLIC_KEY"]
    compute = oci.core.ComputeClient(cfg)
    net = oci.core.VirtualNetworkClient(cfg)
    identity = oci.identity.IdentityClient(cfg)

    found = existing_families(compute, compartment)
    for family, name in found.items():
        log(f"{family} already exists ({name}); not hunting it again")
    if len(found) == 2:
        log("Both A1 and AMD exist. Hunt complete; disable the workflow.")
        return 0

    ads = [ad.name for ad in
           identity.list_availability_domains(compartment_id=compartment).data]
    log(f"region {REGION}, ADs: {', '.join(ads)}")
    subnet_id = pick_subnet(net, compartment)

    # Build this run's try list, rotating the starting point by time so
    # every AD and size gets tried first sometimes. Whichever family is
    # still missing stays in the hunt; a created family drops out.
    tries = []
    if "A1" not in found:
        a1_image = pick_image(compute, compartment, "VM.Standard.A1.Flex")
        for ocpus, mem in A1_SIZES:
            for ad in ads:
                tries.append(("VM.Standard.A1.Flex", ocpus, mem,
                              A1_BOOT_GB, a1_image, ad, "nebula-a1-server"))
    if "AMD" not in found:
        amd_image = pick_image(compute, compartment, "VM.Standard.E2.1.Micro")
        for ad in ads[1:2]:  # AMD micro limit is 2 only in AD-2; AD-1/3 limit 0 -> 404
            tries.append(("VM.Standard.E2.1.Micro", 1, 1,
                          AMD_BOOT_GB, amd_image, ad, "nebula-amd-server"))

    # Interleave families so AMD is not starved behind 9 A1 tries, then
    # rotate by the clock and cap the run.
    a1_tries = [t for t in tries if t[0].endswith("A1.Flex")]
    amd_tries = [t for t in tries if t[0].endswith("E2.1.Micro")]
    ordered = []
    while a1_tries or amd_tries:
        if a1_tries:
            ordered.append(a1_tries.pop(0))
        if a1_tries:
            ordered.append(a1_tries.pop(0))
        if amd_tries:
            ordered.append(amd_tries.pop(0))
    if ordered:
        start = int(time.time() // 600) % len(ordered)
        ordered = ordered[start:] + ordered[:start]
    ordered = ordered[:MAX_TRIES_PER_RUN]

    made = []
    for index, (shape, ocpus, mem, boot_gb, image_id, ad, name) in enumerate(ordered):
        if index:
            time.sleep(SLEEP_BETWEEN_TRIES)
        result = try_launch(compute, compartment, ad, shape, ocpus, mem,
                            boot_gb, image_id, subnet_id, ssh_pub, name)
        if result == "success":
            made.append(shape)
            # A family just got created; end this run cleanly. The next
            # run's duplicate check keeps hunting only the other family.
            log("Created one server this run; stopping here on purpose.")
            return 0
        if result == "ratelimit":
            log("429 rate limit: stopping the round now. The next "
                "scheduled run will try again; do not run a second "
                "hunt alongside.")
            return 0
        if result == "limit":
            log("Limit/quota error: check Always Free limits before "
                "the next run; continuing with other tries.")
            continue
        if result == "fatal":
            log("Config/permission error: fix this before hunting more.")
            return 1

    log("Round complete, no capacity yet. Nothing was created.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
