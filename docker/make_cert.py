"""Create a self-signed TLS certificate for the office install, unless one is already there.
Usage: python make_cert.py CERT_FILE KEY_FILE
The certificate covers every name in DJANGO_ALLOWED_HOSTS (e.g. 10.10.8.49, localhost), so the
browser shows one "not private" warning to accept, then works. To use a real certificate instead,
put it at the same paths (docker-data/certs/server.crt and server.key) and restart the container."""
import datetime
import ipaddress
import os
import pathlib
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

cert_path, key_path = map(pathlib.Path, sys.argv[1:3])
if cert_path.exists() and key_path.exists():
    sys.exit(0)

hosts = [h.strip() for h in os.environ.get('DJANGO_ALLOWED_HOSTS', '').split(',')
         if h.strip() and h.strip() != '*'] or ['localhost']
names = []
for h in dict.fromkeys(hosts + ['localhost', '127.0.0.1']):
    try:
        names.append(x509.IPAddress(ipaddress.ip_address(h)))
    except ValueError:
        names.append(x509.DNSName(h.lstrip('.')))

key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hosts[0]),
                     x509.NameAttribute(NameOID.ORGANIZATION_NAME, 'Ah Liki IMS')])
now = datetime.datetime.now(datetime.timezone.utc)
cert = (x509.CertificateBuilder()
        .subject_name(subject).issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256()))

cert_path.parent.mkdir(parents=True, exist_ok=True)
key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
key_path.chmod(0o600)
cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
print(f'Created a self-signed certificate for {", ".join(hosts)} at {cert_path}')
