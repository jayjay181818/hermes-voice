"""Offline, one-use certificate provisioning. No CA key is retained."""
from datetime import datetime, timedelta, timezone
import base64
from ipaddress import ip_address, ip_network
import json
import os
from pathlib import Path
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


_HOME = [ip_network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10')]


def home_address(address):
    """A literal IPv4 address on the owner's own network or tailnet. Never a wildcard or public one."""
    return any(ip_address(address) in net for net in _HOME)


def speaker_settings(client, address, port):
    """What the owner pastes into the speaker add-on's card. The identity is a secret."""
    def der(name, load):
        return base64.b64encode(load((client/name).read_bytes())).decode()
    encoding = serialization.Encoding.DER
    cert = lambda raw: x509.load_pem_x509_certificate(raw).public_bytes(encoding)
    key = lambda raw: serialization.load_pem_private_key(raw, None).private_bytes(
        encoding, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return {'relay': f'{address}:{port}', 'trust': der('ca.pem', cert),
            'identity': der('client.pem', cert)+'.'+der('client.key', key)}


def issue(root, address):
    ip = ip_address(address)
    if not ip.is_loopback and not home_address(address):
        raise ValueError('only a private home or tunnel address, or loopback for testing')
    root.mkdir(mode=0o700, exist_ok=False)
    now = datetime.now(timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'Voice private link')])

    def cert(subject, key, is_ca=False, purpose=None):
        b = (x509.CertificateBuilder().subject_name(subject).issuer_name(name)
             .not_valid_before(now-timedelta(minutes=1)).not_valid_after(now+timedelta(days=90))
             .serial_number(x509.random_serial_number()).public_key(key.public_key())
             .add_extension(x509.BasicConstraints(is_ca, 0 if is_ca else None), critical=True)
             .add_extension(x509.KeyUsage(not is_ca,False,False,False,False,is_ca,is_ca,
                                           None,None),critical=True)
             .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),False)
             .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),False))
        if purpose is not None:
            b = b.add_extension(x509.ExtendedKeyUsage([purpose]), False)
        if purpose == ExtendedKeyUsageOID.SERVER_AUTH:
            b = b.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip)]), False)
        return b.sign(ca_key, hashes.SHA256())

    def write(path, data):
        with os.fdopen(os.open(path,os.O_WRONLY|os.O_EXCL|os.O_CREAT,0o600),'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())

    pem = serialization.Encoding.PEM
    ca = cert(name,ca_key,True)
    for directory, role, purpose in [('host','server',ExtendedKeyUsageOID.SERVER_AUTH),
                                      ('client','client',ExtendedKeyUsageOID.CLIENT_AUTH)]:
        d = root/directory
        d.mkdir(mode=0o700)
        key = ec.generate_private_key(ec.SECP256R1())
        c = cert(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,role)]),key,purpose=purpose)
        write(d/'ca.pem',ca.public_bytes(pem))
        write(d/(role+'.pem'),c.public_bytes(pem))
        write(d/(role+'.key'),key.private_bytes(pem,serialization.PrivateFormat.PKCS8,
                                                serialization.NoEncryption()))
    return c.fingerprint(hashes.SHA256()).hex()


if __name__ == '__main__':
    parent = Path(sys.argv[1]).resolve(strict=True)
    if parent.stat().st_uid != os.getuid() or parent.stat().st_mode & 0o077:
        raise SystemExit('private output directory required')
    address = sys.argv[2]
    print('Client certificate SHA-256:',issue(parent/'pair',address))
    if len(sys.argv) == 4:  # A speaker add-on rather than HA: also write its three settings, privately.
        path = parent/'pair'/'client'/'speaker.json'
        with os.fdopen(os.open(path,os.O_WRONLY|os.O_EXCL|os.O_CREAT,0o600),'w') as f:
            json.dump(speaker_settings(path.parent,address,int(sys.argv[3])),f,indent=1)
        print('Speaker settings:',path)
