/**
 * Encrypted evidence vault client cryptography (Phase 04 + security remediation).
 *
 * Format v2 binds all security-relevant metadata in AES-256-GCM AAD (version, algorithm, case id,
 * evidence id, object id, MIME, plaintext size, DEK key id, display name and a keyed plaintext
 * commitment). No unsalted plaintext SHA-256 is exposed in new envelopes.
 *
 * Recipient public keys are verified against the pinned Ed25519 registry authority before use.
 * Browsers without WebCrypto X25519/Ed25519 fail closed with an explicit error; there is no
 * weaker fallback. Format v1 is legacy read-only for previously stored evidence.
 */

import { x25519 } from '@noble/curves/ed25519.js';

export class VaultError extends Error {
  constructor(public code: string, message: string) {
    super(message);
    this.name = 'VaultError';
  }
}

export interface VaultGrant {
  recipient_id: string;
  key_id: string;
  key_version?: number;
  scheme: string;
  ephemeral_public_key: string;
  nonce: string;
  wrapped_key: string;
}

export interface VaultEnvelope {
  format: string;
  version: number;
  algorithm: string;
  object_id: string;
  case_id: string;
  evidence_id?: string;
  mime: string;
  plaintext_size: number;
  plaintext_commitment?: string;
  plaintext_sha256?: string;
  nonce: string;
  key_id: string;
  key_grants: VaultGrant[];
  ciphertext_sha256: string;
  ciphertext_length: number;
  display_name?: string;
}

export interface VaultPayload {
  envelope: VaultEnvelope;
  ciphertext_b64: string;
}

export interface SignedRecipientCertificate {
  v: number;
  authority_key_id: string;
  recipient_id: string;
  key_id: string;
  key_version: number;
  algorithm: string;
  public_key: string;
  status: string;
  not_before: string;
  not_after: string;
  issued_at: string;
  rotated_from: string;
  signature: string;
}

export interface VaultRecipientRecord {
  recipient_id: string;
  key_id: string;
  key_version?: number;
  public_key: string;
  certificate?: SignedRecipientCertificate;
}

export interface VerifiedRecipient {
  recipient_id: string;
  key_id: string;
  key_version: number;
  public_key: string;
}

export interface KeyPin {
  keyId: string;
  keyVersion: number;
}

export interface VaultDecryptContext {
  expectedCaseId: string;
  expectedEvidenceId: string;
}

const FORMAT = 'incognito.evidence.vault';
const LEGACY_VERSION = 1;
const VERSION = 2;
const ALGORITHM = 'AES-256-GCM';
const KEY_WRAP_SCHEME = 'X25519-HKDF-SHA256-AES-256-GCM';
const KW_INFO = new TextEncoder().encode('incognito-vault-v1:keywrap');
const KW_INFO_V2 = new TextEncoder().encode('incognito-vault-v2:keywrap');
const COMMIT_INFO = new TextEncoder().encode('incognito-vault-v2:plaintext-commit');
const SUPPORTED_MIMES = new Set(['image/jpeg', 'image/png', 'application/pdf', 'text/plain']);
const CERT_FIELDS = [
  'algorithm',
  'authority_key_id',
  'issued_at',
  'key_id',
  'key_version',
  'not_after',
  'not_before',
  'public_key',
  'recipient_id',
  'rotated_from',
  'status',
  'v',
] as const;
const ED25519_SPKI_PREFIX = new Uint8Array([
  0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x03, 0x21, 0x00,
]);

function subtle(): SubtleCrypto {
  const c = globalThis.crypto;
  if (!c || !c.subtle) {
    throw new VaultError('webcrypto_unavailable', 'This browser does not provide WebCrypto.');
  }
  return c.subtle;
}

export function b64urlToBytes(value: string): Uint8Array {
  const padded = value.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(value.length / 4) * 4, '=');
  const binary = atob(padded);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) out[i] = binary.charCodeAt(i);
  return out;
}

export function bytesToB64url(bytes: Uint8Array): string {
  let binary = '';
  for (const b of bytes) binary += String.fromCharCode(b);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

export function base64ToBytes(value: string): Uint8Array {
  const binary = atob(value);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) out[i] = binary.charCodeAt(i);
  return out;
}

function utf8(value: string): Uint8Array {
  return new TextEncoder().encode(value);
}

function hex(bytes: Uint8Array): string {
  return Array.from(bytes)
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

async function sha256Hex(data: Uint8Array): Promise<string> {
  const digest = await subtle().digest('SHA-256', data as BufferSource);
  return hex(new Uint8Array(digest));
}

function canonicalAadV1(env: VaultEnvelope): Uint8Array {
  return utf8(
    `incognito-vault-v1|${env.algorithm}|case=${env.case_id}|object=${env.object_id}` +
      `|mime=${env.mime}|size=${env.plaintext_size}|plaintext_sha256=${env.plaintext_sha256}`,
  );
}

function canonicalAadV2(env: VaultEnvelope): Uint8Array {
  return utf8(
    `incognito-vault-v2|${env.algorithm}|case=${env.case_id}|evidence=${env.evidence_id}` +
      `|object=${env.object_id}|mime=${env.mime}|size=${env.plaintext_size}|key_id=${env.key_id}` +
      `|display_name=${env.display_name ?? 'evidence'}|commitment=${env.plaintext_commitment}`,
  );
}

function keyWrapAadV1(recipientId: string, keyId: string, ephemeralPublicKey: string): Uint8Array {
  return utf8(`incognito-vault-v1|keywrap|${recipientId}|${keyId}|${ephemeralPublicKey}`);
}

function keyWrapAadV2(env: VaultEnvelope, grant: VaultGrant, recipientId: string): Uint8Array {
  return utf8(
    `incognito-vault-v2|keywrap|${recipientId}|${grant.key_id}|${grant.key_version}` +
      `|${grant.ephemeral_public_key}|case=${env.case_id}|evidence=${env.evidence_id}`,
  );
}

async function hkdfKey(shared: Uint8Array, info: Uint8Array): Promise<CryptoKey> {
  const s = subtle();
  const hkdfKey = await s.importKey('raw', shared as BufferSource, 'HKDF', false, ['deriveKey']);
  return s.deriveKey(
    { name: 'HKDF', hash: 'SHA-256', salt: new Uint8Array(0), info: info as BufferSource },
    hkdfKey,
    { name: 'AES-GCM', length: 256 },
    false,
    ['decrypt'],
  );
}

async function plaintextCommitment(dek: Uint8Array, plaintext: Uint8Array): Promise<string> {
  const s = subtle();
  const base = await s.importKey('raw', dek as BufferSource, 'HKDF', false, ['deriveBits']);
  const keyBytes = new Uint8Array(
    await s.deriveBits(
      { name: 'HKDF', hash: 'SHA-256', salt: new Uint8Array(0), info: COMMIT_INFO as BufferSource },
      base,
      256,
    ),
  );
  const hmacKey = await s.importKey('raw', keyBytes as BufferSource, { name: 'HMAC', hash: 'SHA-256' }, false, [
    'sign',
  ]);
  return hex(new Uint8Array(await s.sign('HMAC', hmacKey, plaintext as BufferSource)));
}

function decodeAuthorityPublicKey(authorityPublicKey: string): Uint8Array {
  const raw = authorityPublicKey.trim();
  if (raw.includes('BEGIN PUBLIC KEY')) {
    const body = raw
      .replace('-----BEGIN PUBLIC KEY-----', '')
      .replace('-----END PUBLIC KEY-----', '')
      .replace(/\s+/g, '');
    return base64ToBytes(body);
  }
  let bytes: Uint8Array | null = null;
  try {
    bytes = b64urlToBytes(raw);
  } catch {
    bytes = null;
  }
  if (bytes && bytes.length === 32) {
    const spki = new Uint8Array(ED25519_SPKI_PREFIX.length + 32);
    spki.set(ED25519_SPKI_PREFIX, 0);
    spki.set(bytes, ED25519_SPKI_PREFIX.length);
    return spki;
  }
  throw new VaultError('registry_authority_invalid', 'Registry authority public key is invalid.');
}

/** Verify one Ed25519-signed recipient certificate with the pinned authority key. */
export async function verifyRecipientCertificate(
  certificate: SignedRecipientCertificate,
  authorityPublicKey: string,
  options: { expectedAuthorityKeyId?: string; now?: Date } = {},
): Promise<SignedRecipientCertificate> {
  if (!authorityPublicKey || !authorityPublicKey.trim()) {
    throw new VaultError('registry_authority_unavailable', 'Registry authority public key is not provisioned.');
  }
  if (!certificate || typeof certificate !== 'object') {
    throw new VaultError('certificate_missing', 'Recipient key has no signed certificate.');
  }
  const allowed = new Set<string>([...CERT_FIELDS, 'signature']);
  const keys = Object.keys(certificate);
  if (keys.length !== allowed.size || keys.some((k) => !allowed.has(k))) {
    throw new VaultError('invalid_certificate', 'Certificate fields do not match the format.');
  }
  if (certificate.v !== 1) {
    throw new VaultError('unsupported_certificate_version', 'Unsupported certificate version.');
  }
  if (options.expectedAuthorityKeyId && certificate.authority_key_id !== options.expectedAuthorityKeyId) {
    throw new VaultError('authority_mismatch', 'Certificate was issued by another authority.');
  }
  if (certificate.algorithm !== 'X25519') {
    throw new VaultError('unsupported_key_algorithm', 'Recipient key algorithm is not X25519.');
  }
  if (!Number.isInteger(certificate.key_version) || certificate.key_version < 1) {
    throw new VaultError('invalid_key_version', 'Key version must be a positive integer.');
  }
  if (certificate.status !== 'active' && certificate.status !== 'revoked') {
    throw new VaultError('invalid_status', 'Unknown certificate status.');
  }
  const pubRaw = b64urlToBytes(certificate.public_key);
  if (pubRaw.length !== 32) {
    throw new VaultError('invalid_public_key', 'Recipient public key is not a 32-byte X25519 key.');
  }
  const canonical: Record<string, unknown> = {};
  for (const field of CERT_FIELDS) canonical[field] = certificate[field];
  const message = utf8(JSON.stringify(canonical));
  const signature = b64urlToBytes(certificate.signature);
  if (signature.length !== 64) {
    throw new VaultError('invalid_signature_encoding', 'Signature is not valid base64url.');
  }
  let valid = false;
  try {
    const der = decodeAuthorityPublicKey(authorityPublicKey);
    const key = await subtle().importKey('spki', der as BufferSource, { name: 'Ed25519' }, false, ['verify']);
    valid = await subtle().verify('Ed25519', key, signature as BufferSource, message as BufferSource);
  } catch (e) {
    if (e instanceof VaultError) throw e;
    if (e instanceof DOMException && (e.name === 'NotSupportedError' || e.name === 'TypeError')) {
      throw new VaultError(
        'registry_verification_unsupported',
        'This browser does not support Ed25519 certificate verification; encryption is disabled.',
      );
    }
    throw new VaultError('invalid_signature', 'Certificate signature is not valid.');
  }
  if (!valid) {
    throw new VaultError('invalid_signature', 'Certificate signature is not valid.');
  }
  const notBefore = Date.parse(certificate.not_before);
  const notAfter = Date.parse(certificate.not_after);
  if (Number.isNaN(notBefore) || Number.isNaN(notAfter) || notAfter <= notBefore) {
    throw new VaultError('invalid_validity', 'Certificate validity period is invalid.');
  }
  const now = (options.now ?? new Date()).getTime();
  if (now < notBefore) throw new VaultError('not_yet_valid', 'Certificate is not valid yet.');
  if (now > notAfter) throw new VaultError('certificate_expired', 'Certificate has expired.');
  if (certificate.status === 'revoked') {
    throw new VaultError('certificate_revoked', 'Recipient key has been revoked.');
  }
  if (!certificate.recipient_id || !certificate.key_id) {
    throw new VaultError('invalid_certificate', 'Recipient id and key id are required.');
  }
  return certificate;
}

/** Verify all recipient keys from the server response before encrypting; reject replacement/rollback. */
export async function verifyRecipients(
  body: { recipients?: VaultRecipientRecord[] },
  authorityPublicKey: string,
  options: {
    expectedAuthorityKeyId?: string;
    pins?: Record<string, KeyPin>;
    now?: Date;
  } = {},
): Promise<{ recipients: VerifiedRecipient[]; pins: Record<string, KeyPin> }> {
  if (!authorityPublicKey || !authorityPublicKey.trim()) {
    throw new VaultError(
      'registry_authority_unavailable',
      'Registry authority public key is not provisioned; encryption is disabled.',
    );
  }
  const list = body.recipients;
  if (!Array.isArray(list) || list.length === 0) {
    throw new VaultError('recipient_keys_unavailable', 'No recipient keys are available.');
  }
  const pins: Record<string, KeyPin> = { ...(options.pins ?? {}) };
  const recipients: VerifiedRecipient[] = [];
  for (const item of list) {
    if (!item.certificate) {
      throw new VaultError('certificate_missing', 'Recipient key has no signed certificate.');
    }
    const cert = await verifyRecipientCertificate(item.certificate, authorityPublicKey, {
      expectedAuthorityKeyId: options.expectedAuthorityKeyId,
      now: options.now,
    });
    if (
      cert.recipient_id !== item.recipient_id ||
      cert.key_id !== item.key_id ||
      cert.public_key !== item.public_key ||
      (item.key_version !== undefined && item.key_version !== cert.key_version)
    ) {
      throw new VaultError('certificate_field_mismatch', 'Response fields do not match the signed certificate.');
    }
    const pin = pins[cert.recipient_id];
    if (pin) {
      if (pin.keyId === cert.key_id && pin.keyVersion !== cert.key_version) {
        throw new VaultError('invalid_key_version', 'Key version changed without rotation.');
      }
      if (cert.key_version < pin.keyVersion) {
        throw new VaultError('key_rollback_rejected', 'Recipient key version rolled back.');
      }
      if (cert.key_id !== pin.keyId) {
        if (cert.key_version <= pin.keyVersion || cert.rotated_from !== pin.keyId) {
          throw new VaultError(
            'unauthenticated_key_replacement',
            'Recipient key changed without an authenticated rotation.',
          );
        }
      }
    }
    pins[cert.recipient_id] = { keyId: cert.key_id, keyVersion: cert.key_version };
    recipients.push({
      recipient_id: cert.recipient_id,
      key_id: cert.key_id,
      key_version: cert.key_version,
      public_key: cert.public_key,
    });
  }
  return { recipients, pins };
}

export function validateEnvelopeBasics(env: VaultEnvelope, context?: VaultDecryptContext): void {
  if (!env || env.format !== FORMAT) throw new VaultError('unsupported_format', 'Unknown encryption format.');
  if (env.algorithm !== ALGORITHM) throw new VaultError('unsupported_algorithm', 'Unsupported algorithm.');
  if (env.version !== VERSION && env.version !== LEGACY_VERSION) {
    throw new VaultError('unsupported_version', 'Unsupported encryption version.');
  }
  if (env.version === VERSION) {
    if (!context?.expectedCaseId || !context?.expectedEvidenceId) {
      throw new VaultError('context_required', 'Expected case id and evidence id are required for decryption.');
    }
    if (env.case_id !== context.expectedCaseId) {
      throw new VaultError('case_mismatch', 'Envelope case does not match the expected case.');
    }
    if (env.evidence_id !== context.expectedEvidenceId) {
      throw new VaultError('evidence_mismatch', 'Envelope evidence does not match the expected record.');
    }
    if (!/^EVD-[A-Za-z0-9]{4,32}$/.test(env.evidence_id ?? '')) {
      throw new VaultError('invalid_envelope', 'Invalid evidence id.');
    }
    if (!/^[0-9a-f]{64}$/.test(env.plaintext_commitment ?? '')) {
      throw new VaultError('invalid_envelope', 'Invalid plaintext commitment.');
    }
  } else if (!/^[0-9a-f]{64}$/.test(env.plaintext_sha256 ?? '')) {
    throw new VaultError('invalid_envelope', 'Invalid legacy plaintext digest.');
  }
  if (!/^[a-f0-9]{32}$/.test(env.object_id ?? '')) {
    throw new VaultError('invalid_envelope', 'Invalid object id.');
  }
  if (!SUPPORTED_MIMES.has(env.mime)) {
    throw new VaultError('unsupported_type', 'Unsupported evidence type.');
  }
  if (!Number.isInteger(env.plaintext_size) || env.plaintext_size <= 0) {
    throw new VaultError('invalid_envelope', 'Invalid plaintext size.');
  }
  if (!/^[A-Za-z0-9._:-]{1,80}$/.test(env.key_id ?? '')) {
    throw new VaultError('invalid_envelope', 'Invalid key id.');
  }
  if (!Array.isArray(env.key_grants) || env.key_grants.length === 0) {
    throw new VaultError('missing_key_envelope', 'No key envelope present.');
  }
}

/**
 * Decrypts vault evidence in the browser. Format v2 requires the expected case and evidence id
 * from the request context. Every failure raises VaultError; no plaintext fallback exists.
 */
export async function decryptVaultEvidence(
  envelope: VaultEnvelope,
  ciphertext: Uint8Array,
  recipientId: string,
  privateKeyB64: string,
  context?: VaultDecryptContext,
): Promise<{ plaintext: Uint8Array; mime: string; name: string }> {
  const s = subtle();
  validateEnvelopeBasics(envelope, context);
  if (ciphertext.length !== envelope.ciphertext_length) {
    throw new VaultError('ciphertext_length_mismatch', 'Ciphertext length does not match envelope.');
  }
  const ctSha = await sha256Hex(ciphertext);
  if (ctSha !== envelope.ciphertext_sha256) {
    throw new VaultError('ciphertext_hash_mismatch', 'Ciphertext does not match envelope fingerprint.');
  }
  const matching = envelope.key_grants.filter((g) => g.recipient_id === recipientId);
  if (matching.length === 0) throw new VaultError('no_key_grant', 'No key envelope exists for this recipient.');
  if (matching.length > 1) throw new VaultError('invalid_envelope', 'Duplicate recipient key grant.');
  const grant = matching[0];
  if (grant.scheme !== KEY_WRAP_SCHEME) throw new VaultError('unsupported_key_wrap', 'Unsupported key wrap.');
  if (!/^[A-Za-z0-9._:-]{1,80}$/.test(grant.key_id ?? '')) {
    throw new VaultError('invalid_envelope', 'Invalid grant key id.');
  }
  if (envelope.version === VERSION) {
    if (!Number.isInteger(grant.key_version) || (grant.key_version ?? 0) < 1) {
      throw new VaultError('invalid_envelope', 'Invalid grant key version.');
    }
  }
  const info = envelope.version === VERSION ? KW_INFO_V2 : KW_INFO;
  let dek: Uint8Array;
  try {
    const privBytes = b64urlToBytes(privateKeyB64);
    if (privBytes.length !== 32) throw new VaultError('invalid_key_material', 'Invalid recipient private key.');
    const ephBytes = b64urlToBytes(grant.ephemeral_public_key);
    if (ephBytes.length !== 32) throw new VaultError('invalid_envelope', 'Invalid ephemeral key.');
    // WebCrypto X25519 is not available in current browsers (Chrome/Safari/Firefox vary). Use the
    // audited @noble/curves X25519 implementation (same primitive/strength; not a weaker fallback);
    // HKDF and AES-GCM remain WebCrypto and fail closed when WebCrypto is absent.
    let shared: Uint8Array;
    try {
      shared = x25519.getSharedSecret(privBytes, ephBytes);
    } catch {
      throw new VaultError('key_unwrap_failed', 'Could not unwrap the evidence key.');
    }
    const kek = await hkdfKey(shared, info);
    const wrapped = b64urlToBytes(grant.wrapped_key);
    if (wrapped.length !== 48) throw new VaultError('invalid_envelope', 'Invalid wrapped key.');
    const wrapNonce = b64urlToBytes(grant.nonce);
    if (wrapNonce.length !== 12) throw new VaultError('invalid_envelope', 'Invalid key-wrap nonce.');
    const wrapAad =
      envelope.version === VERSION
        ? keyWrapAadV2(envelope, grant, recipientId)
        : keyWrapAadV1(recipientId, grant.key_id, grant.ephemeral_public_key);
    let dekBuf: ArrayBuffer;
    try {
      dekBuf = await s.decrypt(
        { name: 'AES-GCM', iv: wrapNonce as BufferSource, additionalData: wrapAad as BufferSource, tagLength: 128 },
        kek,
        wrapped as BufferSource,
      );
    } catch {
      throw new VaultError('key_unwrap_failed', 'Could not unwrap the evidence key with this private key.');
    }
    dek = new Uint8Array(dekBuf);
    if (dek.length !== 32) throw new VaultError('invalid_key_material', 'Unwrapped key has the wrong length.');
  } catch (e) {
    if (e instanceof VaultError) throw e;
    throw new VaultError('key_unwrap_failed', 'Could not unwrap the evidence key.');
  }
  try {
    const aesKey = await s.importKey('raw', dek as BufferSource, { name: 'AES-GCM' }, false, ['decrypt']);
    const nonce = b64urlToBytes(envelope.nonce);
    if (nonce.length !== 12) throw new VaultError('invalid_nonce', 'AES-GCM nonce must be 96 bits.');
    const aad = envelope.version === VERSION ? canonicalAadV2(envelope) : canonicalAadV1(envelope);
    let plainBuf: ArrayBuffer;
    try {
      plainBuf = await s.decrypt(
        { name: 'AES-GCM', iv: nonce as BufferSource, additionalData: aad as BufferSource, tagLength: 128 },
        aesKey,
        ciphertext as BufferSource,
      );
    } catch {
      throw new VaultError(
        'authentication_failed',
        'Ciphertext, authentication tag, nonce or associated metadata is invalid.',
      );
    }
    const plaintext = new Uint8Array(plainBuf);
    if (plaintext.length !== envelope.plaintext_size) {
      throw new VaultError('authentication_failed', 'Plaintext size does not match authenticated metadata.');
    }
    if (envelope.version === VERSION) {
      if ((await plaintextCommitment(dek, plaintext)) !== envelope.plaintext_commitment) {
        throw new VaultError('authentication_failed', 'Plaintext commitment does not match authenticated metadata.');
      }
    } else if ((await sha256Hex(plaintext)) !== envelope.plaintext_sha256) {
      throw new VaultError('authentication_failed', 'Plaintext digest does not match authenticated metadata.');
    }
    return { plaintext, mime: envelope.mime, name: envelope.display_name || 'evidence' };
  } catch (e) {
    if (e instanceof VaultError) throw e;
    throw new VaultError('decryption_failed', 'Evidence could not be decrypted.');
  }
}

export { VERSION as VAULT_VERSION, LEGACY_VERSION as VAULT_LEGACY_VERSION };
