// Real-browser WebCrypto interoperability test harness (headless Chrome/Chromium).
import fixture from '../../shared/security_test_vectors.json';
import {
  VaultError,
  base64ToBytes,
  b64urlToBytes,
  bytesToB64url,
  decryptVaultEvidence,
  verifyRecipientCertificate,
  verifyRecipients,
} from '../src/services/vaultCrypto';

type Result = { name: string; ok: boolean; detail?: string };

async function run(): Promise<void> {
  const results: Result[] = [];
  const check = async (name: string, fn: () => Promise<void>) => {
    try {
      await fn();
      results.push({ name, ok: true });
    } catch (e) {
      results.push({ name, ok: false, detail: String((e as { code?: string })?.code ?? e) });
    }
  };
  const expectCode = async (fn: () => Promise<unknown>, code: string) => {
    try {
      await fn();
    } catch (e) {
      if (e instanceof VaultError && e.code === code) return;
      throw new Error(`expected ${code}, got ${(e as { code?: string })?.code ?? e}`);
    }
    throw new Error(`expected ${code}, no error thrown`);
  };

  let ed25519 = false;
  let x25519WebCrypto = false;
  try {
    await crypto.subtle.importKey('raw', new Uint8Array(32), { name: 'Ed25519' }, false, ['verify']);
    ed25519 = true;
  } catch {
    ed25519 = false;
  }
  try {
    const k = await crypto.subtle.importKey('raw', new Uint8Array(32).fill(1), { name: 'X25519' }, false, [
      'deriveBits',
    ]);
    const p = await crypto.subtle.importKey('raw', new Uint8Array(32).fill(2), { name: 'X25519' }, false, []);
    await crypto.subtle.deriveBits({ name: 'X25519', public: p }, k, 256);
    x25519WebCrypto = true;
  } catch {
    x25519WebCrypto = false;
  }

  const recipient = fixture.recipient;
  const certs = fixture.certificates as Record<string, Record<string, unknown>>;

  await check('certificate verifies (Ed25519 WebCrypto)', async () => {
    if (!ed25519) throw new VaultError('registry_verification_unsupported', 'Ed25519 absent in this browser');
    await verifyRecipientCertificate(certs.valid as never, fixture.authority_public_pem, {
      expectedAuthorityKeyId: fixture.authority_key_id,
    });
    await verifyRecipientCertificate(certs.valid as never, fixture.authority_public_b64url, {
      expectedAuthorityKeyId: fixture.authority_key_id,
    });
  });
  await check('attacker public-key substitution rejected', async () => {
    if (!ed25519) throw new Error('Ed25519 absent');
    const swapped = { ...certs.valid, public_key: fixture.attacker_public_key_b64url };
    await expectCode(() => verifyRecipientCertificate(swapped as never, fixture.authority_public_pem), 'invalid_signature');
    await expectCode(
      () => verifyRecipientCertificate(certs.attacker_signed as never, fixture.authority_public_pem),
      'invalid_signature',
    );
  });
  await check('expired and revoked certificates rejected', async () => {
    if (!ed25519) throw new Error('Ed25519 absent');
    await expectCode(() => verifyRecipientCertificate(certs.expired as never, fixture.authority_public_pem), 'certificate_expired');
    await expectCode(() => verifyRecipientCertificate(certs.revoked as never, fixture.authority_public_pem), 'certificate_revoked');
  });
  await check('rotation pinning rejects rogue replacement and rollback', async () => {
    if (!ed25519) throw new Error('Ed25519 absent');
    const body = (cert: Record<string, unknown>) => ({
      recipients: [
        {
          recipient_id: cert.recipient_id as string,
          key_id: cert.key_id as string,
          key_version: cert.key_version as number,
          public_key: cert.public_key as string,
          certificate: cert as never,
        },
      ],
    });
    const first = await verifyRecipients(body(certs.valid), fixture.authority_public_pem, {
      expectedAuthorityKeyId: fixture.authority_key_id,
    });
    const rotated = await verifyRecipients(body(certs.rotated_v2), fixture.authority_public_pem, {
      expectedAuthorityKeyId: fixture.authority_key_id,
      pins: first.pins,
    });
    await expectCode(
      () =>
        verifyRecipients(body(certs.rogue_v2), fixture.authority_public_pem, {
          expectedAuthorityKeyId: fixture.authority_key_id,
          pins: first.pins,
        }),
      'unauthenticated_key_replacement',
    );
    await expectCode(
      () =>
        verifyRecipients(body(certs.valid), fixture.authority_public_pem, {
          expectedAuthorityKeyId: fixture.authority_key_id,
          pins: rotated.pins,
        }),
      'key_rollback_rejected',
    );
  });
  await check('decrypts Python-generated v2 vector (real X25519+AES-GCM+HKDF+HMAC)', async () => {
    const vec = fixture.python_v2;
    const out = await decryptVaultEvidence(
      vec.envelope as never,
      base64ToBytes(vec.ciphertext_b64),
      recipient.recipient_id,
      recipient.private_key_b64url,
      { expectedCaseId: vec.case_id, expectedEvidenceId: vec.evidence_id },
    );
    if (btoa(String.fromCharCode(...out.plaintext)) !== fixture.plaintext_b64) throw new Error('plaintext mismatch');
  });
  await check('decrypts legacy v1 Python vector', async () => {
    const vec = fixture.python_v1;
    const out = await decryptVaultEvidence(
      vec.envelope as never,
      base64ToBytes(vec.ciphertext_b64),
      recipient.recipient_id,
      recipient.private_key_b64url,
    );
    if (btoa(String.fromCharCode(...out.plaintext)) !== fixture.plaintext_b64) throw new Error('plaintext mismatch');
  });
  await check('v2 context and metadata tampering rejected', async () => {
    const vec = fixture.python_v2;
    const ct = base64ToBytes(vec.ciphertext_b64);
    await expectCode(
      () => decryptVaultEvidence(vec.envelope as never, ct, recipient.recipient_id, recipient.private_key_b64url),
      'context_required',
    );
    await expectCode(
      () =>
        decryptVaultEvidence(vec.envelope as never, ct, recipient.recipient_id, recipient.private_key_b64url, {
          expectedCaseId: 'INC-OTHER',
          expectedEvidenceId: vec.evidence_id,
        }),
      'case_mismatch',
    );
    await expectCode(
      () =>
        decryptVaultEvidence(
          { ...vec.envelope, key_id: 'dek-forged' } as never,
          ct,
          recipient.recipient_id,
          recipient.private_key_b64url,
          { expectedCaseId: vec.case_id, expectedEvidenceId: vec.evidence_id },
        ),
      'authentication_failed',
    );
    await expectCode(
      () =>
        decryptVaultEvidence(
          { ...vec.envelope, display_name: 'evil.txt' } as never,
          ct,
          recipient.recipient_id,
          recipient.private_key_b64url,
          { expectedCaseId: vec.case_id, expectedEvidenceId: vec.evidence_id },
        ),
      'authentication_failed',
    );
    const other = b64urlToBytes(recipient.private_key_b64url);
    other[5] ^= 1;
    await expectCode(
      () =>
        decryptVaultEvidence(vec.envelope as never, ct, recipient.recipient_id, bytesToB64url(other), {
          expectedCaseId: vec.case_id,
          expectedEvidenceId: vec.evidence_id,
        }),
      'key_unwrap_failed',
    );
  });

  const failed = results.filter((r) => !r.ok);
  const payload = {
    pass: results.length - failed.length,
    fail: failed.length,
    failed,
    browserSupport: { ed25519WebCrypto: ed25519, x25519WebCrypto },
  };
  const pre = document.getElementById('result');
  if (pre) pre.textContent = JSON.stringify(payload);
}

run().catch((e) => {
  const pre = document.getElementById('result');
  if (pre) pre.textContent = JSON.stringify({ pass: 0, fail: 1, fatal: String(e) });
});
