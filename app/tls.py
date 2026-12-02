"""HTTPS for office-network access, with a small local certificate authority.

On first start with HTTPS=on, the app creates (in DATA_DIR/tls):

  ca.crt / ca.key          a certificate authority (CA) for this install only
  server.crt / server.key  this machine's certificate, signed by that CA

Staff PCs install ca.crt once (downloadable at https://<server>:<port>/ca.crt);
after that browsers trust the app with no warnings. The CA is name-constrained
to local names and private network addresses, so even if its key leaked it
could not be used to impersonate real websites (google.com, a bank, ...).

The server certificate covers this machine's hostname, hostname.local, its
private IP addresses, localhost, and TLS_HOSTNAMES. It is re-issued
automatically when those change or when it is within 30 days of expiry.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import logging
import os
import socket
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

log = logging.getLogger(__name__)

CA_DAYS = 3650
SERVER_DAYS = 397          # browsers reject longer-lived server certificates
RENEW_BEFORE_DAYS = 30

# What the CA may ever sign for: local names and private/loopback addresses only.
PERMITTED_NETWORKS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10",   # carrier-grade NAT, also used by Tailscale
    "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10",
)]
PERMITTED_DOMAINS = ["localhost", "local", "lan", "home.arpa", "internal"]


@dataclass
class TlsFiles:
    directory: Path

    @property
    def ca_cert(self) -> Path:
        return self.directory / "ca.crt"

    @property
    def ca_key(self) -> Path:
        return self.directory / "ca.key"

    @property
    def cert(self) -> Path:
        return self.directory / "server.crt"

    @property
    def key(self) -> Path:
        return self.directory / "server.key"


def files_for(data_dir: Path) -> TlsFiles:
    return TlsFiles(data_dir / "tls")


# ---------------------------------------------------------------- names

def _hostname() -> str:
    return socket.gethostname().split(".")[0].lower()


def machine_addresses() -> set[str]:
    addrs = {"127.0.0.1", "::1"}
    try:  # the address used to reach the LAN (no packets are sent)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            addrs.add(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            addrs.add(info[4][0].split("%")[0])
    except OSError:
        pass
    return addrs


def dns_allowed(name: str, domains: list[str]) -> bool:
    name = name.lower().rstrip(".")
    return any(name == d or name.endswith("." + d) for d in domains)


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def lan_address() -> str | None:
    """This PC's private network address, for telling staff where to connect."""
    for addr in sorted(machine_addresses()):
        ip = ipaddress.ip_address(addr)
        if ip.version == 4 and not ip.is_loopback and ip_allowed(addr):
            return addr
    return None


def ip_allowed(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip in net for net in PERMITTED_NETWORKS if net.version == ip.version)


def wanted_names(extra_hostnames: list[str], addresses: set[str] | None = None,
                 domains: list[str] | None = None) -> tuple[list[str], list[str], list[str]]:
    """(dns names, ip addresses, skipped) the server certificate should cover."""
    host = _hostname()
    domains = domains if domains is not None else ca_domains(extra_hostnames)
    dns, skipped = [], []
    for name in ["localhost", host, f"{host}.local", *extra_hostnames]:
        name = name.strip().lower().rstrip(".")
        if not name or name in dns:
            continue
        (dns if dns_allowed(name, domains) else skipped).append(name)
    ips = []
    for addr in sorted(addresses if addresses is not None else machine_addresses()):
        (ips if ip_allowed(addr) else skipped).append(addr)
    return dns, ips, skipped


def ca_domains(extra_hostnames: list[str]) -> list[str]:
    return sorted({*PERMITTED_DOMAINS, _hostname(), *(h.strip().lower() for h in extra_hostnames if h.strip())})


# ---------------------------------------------------------------- creation

def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _key_pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def create_ca(files: TlsFiles, domains: list[str]) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Open Source Access (local)"),
        x509.NameAttribute(NameOID.COMMON_NAME, f"Open Source Access CA - {_hostname()}"),
    ])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=CA_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=False, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
            encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.NameConstraints(
            permitted_subtrees=[x509.DNSName(d) for d in domains]
            + [x509.IPAddress(n) for n in PERMITTED_NETWORKS],
            excluded_subtrees=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    _write_private(files.ca_key, _key_pem(key))
    files.ca_cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    for p in (files.cert, files.key):  # old server cert was signed by the old CA
        p.unlink(missing_ok=True)


def load_ca(files: TlsFiles):
    cert = x509.load_pem_x509_certificate(files.ca_cert.read_bytes())
    key = serialization.load_pem_private_key(files.ca_key.read_bytes(), password=None)
    return cert, key


def ca_permitted_domains(ca_cert) -> list[str]:
    nc = ca_cert.extensions.get_extension_for_class(x509.NameConstraints).value
    return [s.value for s in nc.permitted_subtrees or [] if isinstance(s, x509.DNSName)]


def create_server_cert(files: TlsFiles, dns: list[str], ips: list[str]) -> None:
    ca_cert, ca_key = load_ca(files)
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, dns[0] if dns else ips[0])]))
        .issuer_name(ca_cert.subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=SERVER_DAYS))
        .add_extension(x509.SubjectAlternativeName(
            [x509.DNSName(d) for d in dns] + [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]),
            critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False,
            encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                       critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    _write_private(files.key, _key_pem(key))
    files.cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def _covered(cert) -> tuple[set[str], set[str]]:
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return ({n.lower() for n in san.get_values_for_type(x509.DNSName)},
            {str(i) for i in san.get_values_for_type(x509.IPAddress)})


def ensure_certificates(data_dir: Path, extra_hostnames: list[str] | None = None,
                        addresses: set[str] | None = None) -> TlsFiles:
    """Create or renew what's needed; return the file paths. Safe to call on every start."""
    extra = [h for h in (extra_hostnames or []) if h.strip()]
    files = files_for(data_dir)
    if not (files.ca_cert.is_file() and files.ca_key.is_file()):
        create_ca(files, ca_domains(extra))
        log.info("Created a local certificate authority in %s", files.directory)
    ca_cert, ca_key = load_ca(files)
    dns, ips, skipped = wanted_names(extra, addresses, ca_permitted_domains(ca_cert))
    for name in skipped:
        if ip_allowed(name) is False and _is_ip(name):
            log.info("HTTPS certificate leaves out %s: only private network addresses are covered", name)
        else:
            log.warning("HTTPS certificate can't cover %r: this install's certificate authority "
                        "doesn't allow that name. To add it, run: python -m app.cli tls --new-ca "
                        "(then reinstall ca.crt on every device)", name)

    renew = True
    if files.cert.is_file() and files.key.is_file():
        cert = x509.load_pem_x509_certificate(files.cert.read_bytes())
        left = cert.not_valid_after_utc - dt.datetime.now(dt.timezone.utc)
        same_names = _covered(cert) == (set(dns), set(ips))
        signed_by_ca = cert.issuer == ca_cert.subject and \
            cert.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value.key_identifier \
            == x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()).digest
        renew = not (same_names and signed_by_ca and left > dt.timedelta(days=RENEW_BEFORE_DAYS))
    if renew:
        create_server_cert(files, dns, ips)
        log.info("Issued HTTPS certificate for %s", ", ".join(dns + ips))
    return files


def describe(data_dir: Path) -> dict | None:
    files = files_for(data_dir)
    if not files.cert.is_file() or not files.ca_cert.is_file():
        return None
    cert = x509.load_pem_x509_certificate(files.cert.read_bytes())
    ca = x509.load_pem_x509_certificate(files.ca_cert.read_bytes())
    dns, ips = _covered(cert)
    return {
        "names": sorted(dns) + sorted(ips, key=lambda a: (":" in a, a)),
        "expires": cert.not_valid_after_utc.date().isoformat(),
        "ca_fingerprint": ca.fingerprint(hashes.SHA256()).hex(":").upper(),
    }
