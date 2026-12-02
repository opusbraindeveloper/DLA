#!/usr/bin/env python3
"""Verify isolated Ubuntu APT evidence. Python stdlib plus system gpgv only.

Usage: python3 verify_sources.py --evidence-root PATH [--output RESULT.json]
Inputs: state/lists/*_{InRelease,Sources,Packages} and downloads/*.
No network, extraction, package installation, or input changes are performed.
The installed Ubuntu keyring is a trust anchor, not independently authenticated.
"""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
from urllib.parse import unquote

EXPECTED = {
    'libxrender-dev_1%3a0.9.10-1.1build1_amd64.deb',
    'libxcb-shm0-dev_1.15-1ubuntu2_amd64.deb',
    'libxcb-render0-dev_1.15-1ubuntu2_amd64.deb',
    'libpixman-1-dev_0.42.2-1build1_amd64.deb',
    'libfreetype-dev_2.13.2+dfsg-1ubuntu0.2_amd64.deb',
    'libfontconfig-dev_2.15.0-1.1ubuntu2_amd64.deb',
    'libbrotli-dev_1.1.0-2ubuntu0.1_amd64.deb',
    "pygobject_3.48.2-1.dsc", "pygobject_3.48.2.orig.tar.xz",
    "pygobject_3.48.2-1.debian.tar.xz",
    "meson_1.3.2-1ubuntu1_all.deb", "ninja-build_1.11.1-2_amd64.deb",
    "libgirepository1.0-dev_1.80.1-1_amd64.deb",
    "libcairo2-dev_1.18.0-3build1_amd64.deb",
    "python3-cairo-dev_1.25.1-2build2_all.deb",
    "libgirepository-1.0-dev_1.80.1-1_amd64.deb",
    "gobject-introspection_1.80.1-1_amd64.deb",
}
PREFIX = "archive.ubuntu.com_ubuntu_dists_"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def regular(path):
    require(path.is_file() and not path.is_symlink(), "Missing or symlink input: " + path.name)
    require(not any(p.is_symlink() for p in path.parents), "Symlink input ancestor")
    return path


def digest(path):
    regular(path)
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
            size += len(block)
    return h.hexdigest(), size


def paragraphs(lines):
    record = {}
    key = None
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line:
            if record:
                yield record
            record, key = {}, None
        elif line[0].isspace():
            require(key is not None, "Orphan continuation")
            record[key] += "\n" + line[1:]
        else:
            key, sep, value = line.partition(":")
            require(bool(sep) and key not in record, "Invalid or duplicate field")
            record[key] = value.lstrip()
    if record:
        yield record


def checksums(value):
    result = {}
    for line in value.splitlines():
        if not line.strip():
            continue
        sha, size, name = line.split()
        require(re.fullmatch(r"[0-9a-f]{64}", sha) is not None, "Invalid SHA256")
        require(name not in result, "Duplicate checksum name")
        result[name] = (sha, int(size))
    return result


def cleartext(text):
    if not text.startswith("-----BEGIN PGP SIGNED MESSAGE-----"):
        return text
    body = text.split("\n\n", 1)[1].split("-----BEGIN PGP SIGNATURE-----", 1)[0]
    return "\n".join(line[2:] if line.startswith("- ") else line for line in body.splitlines())


def verify(root, keyring):
    regular(keyring)
    lists = root / "state/lists"
    downloads = root / "downloads"
    actual = {p.name for p in downloads.iterdir()}
    require(actual == EXPECTED, "Download set differs from expected pinned artifacts")
    report = {
        "schema_version": 1, "status": "verified",
        "trust_anchor": {"name": keyring.name, "sha256": digest(keyring)[0]},
        "releases": [], "indexes": [], "downloads": [],
        "limits": [
            "Trust begins at the supplied installed Ubuntu archive keyring; its provenance is not independently checked.",
            "Signature and SHA256 integrity are checked; current repository freshness and revocation are not certified.",
            "The .dsc uploader signature is not independently checked; its complete bytes are authenticated through signed Ubuntu Sources.",
            "Only the specified pinned downloads and matching local indexes are covered; no build, ABI, runtime, or redistribution clearance is implied."
        ],
    }
    candidates = {name: [] for name in EXPECTED}
    deb_names = {unquote(name): name for name in EXPECTED if name.endswith(".deb")}
    index_count = 0
    releases = sorted(lists.glob(PREFIX + "*_InRelease"))
    require(bool(releases), "No InRelease inputs")
    for release in releases:
        regular(release)
        proc = subprocess.run(["gpgv", "--status-fd", "2", "--output", "-",
                               "--keyring", str(keyring), str(release)],
                              capture_output=True, check=False)
        status = proc.stderr.decode("utf-8", "replace")
        signatures = re.findall(r"^\[GNUPG:\] VALIDSIG ([A-F0-9]+) ", status, re.M)
        require(proc.returncode == 0 and bool(signatures), "gpgv failed: " + release.name)
        fields = next(paragraphs(io.StringIO(proc.stdout.decode("utf-8"))))
        suite = release.name[len(PREFIX):-len("_InRelease")]
        require(fields.get("Origin") == "Ubuntu" and fields.get("Suite") == suite,
                "Unexpected release identity")
        release_hashes = checksums(fields["SHA256"])
        report["releases"].append({
            "file": release.name, "sha256": digest(release)[0],
            "suite": suite, "date": fields.get("Date"),
            "valid_until": fields.get("Valid-Until"), "signers": signatures,
        })
        for index in sorted(lists.glob(PREFIX + suite + "_*")):
            if not index.name.endswith(("_Sources", "_Packages")):
                continue
            relative = index.name[len(PREFIX + suite + "_"):].replace("_", "/")
            expected = release_hashes.get(relative)
            require(expected is not None, "Index absent from signed SHA256: " + index.name)
            got = digest(index)
            require(got == expected, "Index SHA256/size mismatch: " + index.name)
            index_count += 1
            report["indexes"].append({"file": index.name, "release": release.name,
                                      "release_path": relative, "sha256": got[0], "bytes": got[1]})
            with index.open(encoding="utf-8") as stream:
                for record in paragraphs(stream):
                    if index.name.endswith("_Sources"):
                        if record.get("Package") != "pygobject" or record.get("Version") != "3.48.2-1":
                            continue
                        for name, pair in checksums(record["Checksums-Sha256"]).items():
                            if name in candidates:
                                candidates[name].append((pair, index.name, record["Directory"] + "/" + name))
                    else:
                        filename = record.get("Filename", "")
                        identity = "{Package}_{Version}_{Architecture}.deb".format_map(record)
                        name = deb_names.get(identity)
                        if name in candidates:
                            candidates[name].append(((record["SHA256"], int(record["Size"])), index.name, filename))
    require(index_count > 0, "No authenticated indexes")
    for name in sorted(EXPECTED):
        got = digest(downloads / name)
        matches = candidates[name]
        require(bool(matches), "No authenticated record for " + name)
        require(all(pair == got for pair, _, _ in matches), "Download mismatch: " + name)
        report["downloads"].append({"file": name, "sha256": got[0], "bytes": got[1],
                                    "records": [{"index": idx, "archive_path": path} for _, idx, path in matches]})
    dsc = next(paragraphs(io.StringIO(cleartext((downloads / "pygobject_3.48.2-1.dsc").read_text()))))
    require(dsc["Source"] == "pygobject" and dsc["Version"] == "3.48.2-1", "Unexpected DSC identity")
    dsc_hashes = checksums(dsc["Checksums-Sha256"])
    for name in ("pygobject_3.48.2.orig.tar.xz", "pygobject_3.48.2-1.debian.tar.xz"):
        require(digest(downloads / name) == dsc_hashes[name], "DSC payload mismatch")
    report["dsc_payload_sha256_verified"] = True
    with tarfile.open(downloads / "pygobject_3.48.2-1.debian.tar.xz", "r:xz") as archive:
        member = archive.getmember("debian/copyright")
        require(member.isfile(), "Copyright member is not a regular file")
        copyright_bytes = archive.extractfile(member).read()
    license_records = list(paragraphs(io.StringIO(copyright_bytes.decode("utf-8"))))
    require(license_records[1]["Files"] == "*" and license_records[1]["License"].splitlines()[0] == "LGPL-2.1+", "Unexpected default license")
    require(license_records[2]["Files"].split() == ["gi/pygi-property.*", "gi/pygi-signal-closure.h", "gi/pygi-foreign*"] and license_records[2]["License"].splitlines()[0] == "Expat", "Unexpected license exceptions")
    report["source_license_scope"] = {
        "evidence": "pygobject_3.48.2-1.debian.tar.xz:debian/copyright",
        "evidence_sha256": hashlib.sha256(copyright_bytes).hexdigest(),
        "default": "LGPL-2.1+",
        "exceptions": [{"files": ["gi/pygi-property.*", "gi/pygi-signal-closure.h", "gi/pygi-foreign*"], "license": "Expat"}],
        "scope": "Summary of authenticated Debian source copyright metadata only; dependency licenses and actual binary composition require separate review. No legal clearance is claimed."
    }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-root", type=Path, required=True)
    parser.add_argument("--keyring", type=Path, default=Path("/usr/share/keyrings/ubuntu-archive-keyring.gpg"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        result = verify(args.evidence_root.absolute(), args.keyring.absolute())
    except (ValueError, KeyError, OSError, StopIteration, tarfile.TarError) as exc:
        parser.exit(1, "Verification failed: " + str(exc) + "\n")
    payload = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        # Refuse overwrite or symlink traversal. Results contain basenames only.
        require(not any(p.is_symlink() for p in args.output.absolute().parents), "Symlink output ancestor")
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(payload)
    else:
        print(payload, end="")


if __name__ == "__main__":
    main()
