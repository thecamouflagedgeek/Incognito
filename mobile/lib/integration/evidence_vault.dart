import 'dart:convert';
import 'dart:typed_data';

import 'package:cryptography/cryptography.dart';

import 'secret_store.dart' show randomBytes;

/// Client-side encrypted evidence vault (Phase 04 + security remediation).
///
/// Format v2 (current):
///  * AES-256-GCM with AAD binding version, algorithm, case id, evidence id, object id,
///    MIME, plaintext size, DEK key id, display name and a keyed plaintext commitment.
///  * No unsalted plaintext SHA-256 is exposed. The commitment is
///    HMAC-SHA256(HKDF-SHA256(DEK, info="incognito-vault-v2:plaintext-commit"), plaintext).
///  * Every recipient key is an Ed25519-signed certificate from the pinned registry authority.
///    Missing, expired, revoked, invalid or unauthenticated replacement certificates are rejected
///    before any evidence is encrypted.
///
/// Format v1 is legacy read-only for previously stored evidence.
class VaultException implements Exception {
  VaultException(this.code, this.message);
  final String code;
  final String message;
  @override
  String toString() => 'VaultException($code): $message';
}

class VaultRecipient {
  const VaultRecipient(
    this.recipientId,
    this.keyId,
    this.publicKey, {
    this.keyVersion = 1,
  });
  final String recipientId;
  final String keyId;

  /// base64url (unpadded) 32-byte X25519 public key.
  final String publicKey;
  final int keyVersion;
}

typedef VaultKeyPin = ({String keyId, int keyVersion});

class EvidenceVault {
  static const format = 'incognito.evidence.vault';
  static const version = 2;
  static const legacyVersion = 1;
  static const algorithm = 'AES-256-GCM';
  static const keyWrapScheme = 'X25519-HKDF-SHA256-AES-256-GCM';
  static const certificateVersion = 1;

  /// Provisioned with --dart-define=VAULT_REGISTRY_AUTHORITY_KEY=... (pinned Ed25519 key,
  /// base64url raw 32 bytes or SPKI PEM). Empty means fail closed (no encryption).
  static const pinnedAuthorityPublicKey =
      String.fromEnvironment('VAULT_REGISTRY_AUTHORITY_KEY', defaultValue: '');
  static const pinnedAuthorityKeyId =
      String.fromEnvironment('VAULT_REGISTRY_AUTHORITY_KEY_ID', defaultValue: '');

  static const supportedMimes = {
    'image/jpeg',
    'image/png',
    'application/pdf',
    'text/plain',
  };

  static final AesGcm _aes = AesGcm.with256bits();
  static final X25519 _x25519 = X25519();
  static final Ed25519 _ed25519 = Ed25519();
  static final Hmac _hmac = Hmac.sha256();
  static final Hkdf _hkdf = Hkdf(hmac: Hmac.sha256(), outputLength: 32);
  static final Sha256 _sha256 = Sha256();
  static final List<int> _keyWrapInfo = utf8.encode('incognito-vault-v1:keywrap');
  static final List<int> _keyWrapInfoV2 = utf8.encode('incognito-vault-v2:keywrap');
  static final List<int> _plaintextCommitInfo =
      utf8.encode('incognito-vault-v2:plaintext-commit');

  static final RegExp _evidenceIdPattern = RegExp(r'^EVD-[A-Za-z0-9]{4,32}$');
  static final RegExp _objectIdPattern = RegExp(r'^[a-f0-9]{32}$');
  static final RegExp _keyIdPattern = RegExp(r'^[A-Za-z0-9._:-]{1,80}$');
  static final RegExp _hex64 = RegExp(r'^[0-9a-f]{64}$');

  static const _certificateFields = [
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
  ];

  static String b64u(List<int> bytes) =>
      base64Url.encode(bytes).replaceAll('=', '');

  static Uint8List b64uDecode(String value) {
    final padded = value.padRight((value.length + 3) ~/ 4 * 4, '=');
    return Uint8List.fromList(base64Url.decode(padded));
  }

  static String hex(List<int> bytes) => bytes
      .map((b) => b.toRadixString(16).padLeft(2, '0'))
      .join();

  static String newEvidenceId() => 'EVD-${hex(randomBytes(4)).toUpperCase()}';

  static String canonicalAad({
    required String version,
    required String algorithm,
    required String caseId,
    required String objectId,
    required String mime,
    required int plaintextSize,
    required String plaintextSha256,
  }) =>
      'incognito-vault-v$version|$algorithm|case=$caseId|object=$objectId'
      '|mime=$mime|size=$plaintextSize|plaintext_sha256=$plaintextSha256';

  static String canonicalAadV2({
    required String caseId,
    required String evidenceId,
    required String objectId,
    required String mime,
    required int plaintextSize,
    required String keyId,
    required String displayName,
    required String plaintextCommitment,
  }) =>
      'incognito-vault-v2|$algorithm|case=$caseId|evidence=$evidenceId'
      '|object=$objectId|mime=$mime|size=$plaintextSize|key_id=$keyId'
      '|display_name=$displayName|commitment=$plaintextCommitment';

  static String keyWrapAad(
    String recipientId,
    String keyId,
    String ephemeralPublicKey,
  ) =>
      'incognito-vault-v1|keywrap|$recipientId|$keyId|$ephemeralPublicKey';

  static String keyWrapAadV2({
    required String recipientId,
    required String keyId,
    required int keyVersion,
    required String ephemeralPublicKey,
    required String caseId,
    required String evidenceId,
  }) =>
      'incognito-vault-v2|keywrap|$recipientId|$keyId|$keyVersion'
      '|$ephemeralPublicKey|case=$caseId|evidence=$evidenceId';

  static String sanitizeDisplayName(String? name) {
    var base = (name ?? 'evidence').replaceAll('\\', '/').split('/').last;
    base = base.replaceAll(RegExp(r'[<>:"|?*\x00-\x1f\x7f]'), '').trim();
    if (base.isEmpty ||
        base == '.' ||
        base == '..' ||
        base.contains('..') ||
        base.replaceAll('.', '').isEmpty) {
      return 'evidence';
    }
    return base.length > 120 ? base.substring(0, 120) : base;
  }

  static Future<SecretKey> _hkdfKey(
    SecretKey input,
    List<int> info,
  ) =>
      _hkdf.deriveKey(secretKey: input, nonce: const [], info: info);

  /// Encrypts [plaintext] locally with format v2 and returns the JSON envelope and ciphertext.
  static Future<({Map<String, dynamic> envelope, Uint8List ciphertext})>
      encryptEvidence({
    required Uint8List plaintext,
    required String caseId,
    required String mime,
    required List<VaultRecipient> recipients,
    String? displayName,
    String? objectId,
    String? evidenceId,
  }) async {
    if (plaintext.isEmpty) {
      throw VaultException('invalid_evidence', 'Evidence is empty.');
    }
    if (plaintext.length > 20 * 1024 * 1024) {
      throw VaultException('file_too_large', 'Evidence exceeds 20 MB.');
    }
    if (!supportedMimes.contains(mime)) {
      throw VaultException('unsupported_type', 'Unsupported evidence type.');
    }
    if (recipients.isEmpty) {
      throw VaultException(
        'recipient_keys_unavailable',
        'No investigator encryption keys are provisioned.',
      );
    }
    final object = objectId ?? hex(randomBytes(16));
    final evidence = evidenceId ?? newEvidenceId();
    if (!_evidenceIdPattern.hasMatch(evidence)) {
      throw VaultException('invalid_envelope', 'Invalid evidence id.');
    }
    final keyId = 'dek-${hex(randomBytes(8))}';
    final display = sanitizeDisplayName(displayName);
    // Fresh CSPRNG key and nonce for every encryption; never reused.
    final dek = randomBytes(32);
    final nonce = randomBytes(12);
    final commitKey = await _hkdfKey(SecretKey(dek), _plaintextCommitInfo);
    final commitment = hex(
      (await _hmac.calculateMac(plaintext, secretKey: commitKey)).bytes,
    );
    final aad = utf8.encode(
      canonicalAadV2(
        caseId: caseId,
        evidenceId: evidence,
        objectId: object,
        mime: mime,
        plaintextSize: plaintext.length,
        keyId: keyId,
        displayName: display,
        plaintextCommitment: commitment,
      ),
    );
    final box = await _aes.encrypt(
      plaintext,
      secretKey: SecretKey(dek),
      nonce: nonce,
      aad: aad,
    );
    final ciphertext = Uint8List.fromList([...box.cipherText, ...box.mac.bytes]);
    final grants = <Map<String, dynamic>>[];
    for (final recipient in recipients) {
      final recipientRaw = b64uDecode(recipient.publicKey);
      if (recipientRaw.length != 32 || recipient.keyVersion < 1) {
        throw VaultException(
          'invalid_recipient_key',
          'Recipient public key is invalid.',
        );
      }
      final ephemeral = await _x25519.newKeyPair();
      final ephemeralPub = await ephemeral.extractPublicKey();
      final ephemeralB64 = b64u(ephemeralPub.bytes);
      final shared = await _x25519.sharedSecretKey(
        keyPair: ephemeral,
        remotePublicKey: SimplePublicKey(
          recipientRaw,
          type: KeyPairType.x25519,
        ),
      );
      final kek = await _hkdfKey(shared, _keyWrapInfoV2);
      final wrapNonce = randomBytes(12);
      final wrapAad = utf8.encode(
        keyWrapAadV2(
          recipientId: recipient.recipientId,
          keyId: recipient.keyId,
          keyVersion: recipient.keyVersion,
          ephemeralPublicKey: ephemeralB64,
          caseId: caseId,
          evidenceId: evidence,
        ),
      );
      final wrappedBox = await _aes.encrypt(
        dek,
        secretKey: kek,
        nonce: wrapNonce,
        aad: wrapAad,
      );
      final wrapped = [...wrappedBox.cipherText, ...wrappedBox.mac.bytes];
      if (wrapped.length != 48) {
        throw VaultException('key_wrap_failed', 'Unexpected wrapped key size.');
      }
      grants.add({
        'recipient_id': recipient.recipientId,
        'key_id': recipient.keyId,
        'key_version': recipient.keyVersion,
        'scheme': keyWrapScheme,
        'ephemeral_public_key': ephemeralB64,
        'nonce': b64u(wrapNonce),
        'wrapped_key': b64u(wrapped),
      });
    }
    final cipherSha = hex((await _sha256.hash(ciphertext)).bytes);
    final envelope = <String, dynamic>{
      'format': format,
      'version': version,
      'algorithm': algorithm,
      'object_id': object,
      'case_id': caseId,
      'evidence_id': evidence,
      'mime': mime,
      'plaintext_size': plaintext.length,
      'plaintext_commitment': commitment,
      'nonce': b64u(nonce),
      'key_id': keyId,
      'key_grants': grants,
      'ciphertext_sha256': cipherSha,
      'ciphertext_length': ciphertext.length,
      'display_name': display,
    };
    return (envelope: envelope, ciphertext: ciphertext);
  }

  static Map<String, dynamic> _asMap(Object? value) =>
      Map<String, dynamic>.from(value as Map);

  static int _asInt(Object? value) {
    if (value is int) return value;
    throw VaultException('invalid_envelope', 'Expected an integer field.');
  }

  /// Decrypts format v2 (requires the request context) or legacy v1 envelopes.
  /// Rejects context mismatch, tampered metadata/ciphertext, wrong key and unsupported versions.
  static Future<Uint8List> decryptEvidence({
    required Map<String, dynamic> envelope,
    required Uint8List ciphertext,
    required String recipientId,
    required String privateKey,
    String? expectedCaseId,
    String? expectedEvidenceId,
  }) async {
    if (envelope['format'] != format) {
      throw VaultException('unsupported_format', 'Unknown encryption format.');
    }
    if (envelope['algorithm'] != algorithm) {
      throw VaultException('unsupported_algorithm', 'Unsupported algorithm.');
    }
    final rawVersion = envelope['version'];
    if (rawVersion != legacyVersion && rawVersion != version) {
      throw VaultException('unsupported_version', 'Unsupported encryption version.');
    }
    final v = rawVersion as int;
    if (v == version) {
      if (expectedCaseId == null || expectedEvidenceId == null) {
        throw VaultException(
          'context_required',
          'Expected case id and evidence id are required for decryption.',
        );
      }
      if (envelope['case_id'] != expectedCaseId) {
        throw VaultException(
          'case_mismatch',
          'Envelope case does not match the expected case.',
        );
      }
      if (envelope['evidence_id'] != expectedEvidenceId) {
        throw VaultException(
          'evidence_mismatch',
          'Envelope evidence does not match the expected record.',
        );
      }
      final evId = envelope['evidence_id'];
      if (evId is! String || !_evidenceIdPattern.hasMatch(evId)) {
        throw VaultException('invalid_envelope', 'Invalid evidence id.');
      }
      final commitment = envelope['plaintext_commitment'];
      if (commitment is! String || !_hex64.hasMatch(commitment)) {
        throw VaultException('invalid_envelope', 'Invalid plaintext commitment.');
      }
    } else {
      // Legacy v1 read-only: no expected context binding; legacy fields only.
      final legacySha = envelope['plaintext_sha256'];
      if (legacySha is! String || !_hex64.hasMatch(legacySha)) {
        throw VaultException('invalid_envelope', 'Invalid legacy plaintext digest.');
      }
    }
    final objectId = envelope['object_id'];
    if (objectId is! String || !_objectIdPattern.hasMatch(objectId)) {
      throw VaultException('invalid_envelope', 'Invalid object id.');
    }
    final mime = envelope['mime'];
    if (mime is! String || !supportedMimes.contains(mime)) {
      throw VaultException('unsupported_type', 'Unsupported evidence type.');
    }
    final plainSize = _asInt(envelope['plaintext_size']);
    if (plainSize <= 0) {
      throw VaultException('invalid_envelope', 'Invalid plaintext size.');
    }
    final keyId = envelope['key_id'];
    if (keyId is! String || !_keyIdPattern.hasMatch(keyId)) {
      throw VaultException('invalid_envelope', 'Invalid key id.');
    }
    final envelopeCase = envelope['case_id'];
    if (envelopeCase is! String || envelopeCase.isEmpty) {
      throw VaultException('invalid_envelope', 'Invalid case id.');
    }
    final display = envelope['display_name'] is String
        ? envelope['display_name'] as String
        : 'evidence';
    if (envelope['ciphertext_length'] != ciphertext.length) {
      throw VaultException(
        'ciphertext_length_mismatch',
        'Ciphertext length does not match envelope.',
      );
    }
    final ctSha = hex((await _sha256.hash(ciphertext)).bytes);
    if (envelope['ciphertext_sha256'] != ctSha) {
      throw VaultException(
        'ciphertext_hash_mismatch',
        'Ciphertext does not match envelope fingerprint.',
      );
    }
    final grants = envelope['key_grants'];
    if (grants is! List || grants.isEmpty) {
      throw VaultException('missing_key_envelope', 'No key envelope present.');
    }
    Map<String, dynamic>? grant;
    for (final raw in grants) {
      if (raw is! Map) {
        throw VaultException('invalid_envelope', 'Malformed key grant.');
      }
      final g = _asMap(raw);
      if (g['recipient_id'] == recipientId) {
        if (grant != null) {
          throw VaultException('invalid_envelope', 'Duplicate recipient grant.');
        }
        grant = g;
      }
    }
    if (grant == null) {
      throw VaultException('no_key_grant', 'No key grant for this recipient.');
    }
    final g = grant;
    if (g['scheme'] != keyWrapScheme) {
      throw VaultException('unsupported_key_wrap', 'Unsupported key wrap scheme.');
    }
    final grantKeyId = g['key_id'];
    if (grantKeyId is! String || !_keyIdPattern.hasMatch(grantKeyId)) {
      throw VaultException('invalid_envelope', 'Invalid grant key id.');
    }
    if (v == version && (_asInt(g['key_version']) < 1)) {
      throw VaultException('invalid_envelope', 'Invalid grant key version.');
    }
    try {
      final privRaw = b64uDecode(privateKey);
      if (privRaw.length != 32) {
        throw VaultException('invalid_key_material', 'Invalid private key.');
      }
      final recipientPair = await _x25519.newKeyPairFromSeed(privRaw);
      final ephemeralPub = b64uDecode(g['ephemeral_public_key'] as String);
      if (ephemeralPub.length != 32) {
        throw VaultException('invalid_envelope', 'Invalid ephemeral key.');
      }
      final shared = await _x25519.sharedSecretKey(
        keyPair: recipientPair,
        remotePublicKey: SimplePublicKey(
          ephemeralPub,
          type: KeyPairType.x25519,
        ),
      );
      final kek = await _hkdfKey(shared, v == version ? _keyWrapInfoV2 : _keyWrapInfo);
      final wrapAad = v == version
          ? utf8.encode(keyWrapAadV2(
              recipientId: recipientId,
              keyId: grantKeyId,
              keyVersion: _asInt(g['key_version']),
              ephemeralPublicKey: g['ephemeral_public_key'] as String,
              caseId: envelopeCase,
              evidenceId: envelope['evidence_id'] as String,
            ))
          : utf8.encode(keyWrapAad(
              recipientId,
              grantKeyId,
              g['ephemeral_public_key'] as String,
            ));
      final wrapped = b64uDecode(g['wrapped_key'] as String);
      if (wrapped.length != 48) {
        throw VaultException('invalid_envelope', 'Invalid wrapped key.');
      }
      final List<int> dekBytes;
      try {
        dekBytes = await _aes.decrypt(
          SecretBox(
            wrapped.sublist(0, 32),
            nonce: b64uDecode(g['nonce'] as String),
            mac: Mac(wrapped.sublist(32, 48)),
          ),
          secretKey: kek,
          aad: wrapAad,
        );
      } on SecretBoxAuthenticationError {
        throw VaultException('key_unwrap_failed', 'Could not unwrap key.');
      }
      final aad = utf8.encode(v == version
          ? canonicalAadV2(
              caseId: envelopeCase,
              evidenceId: envelope['evidence_id'] as String,
              objectId: objectId,
              mime: mime,
              plaintextSize: plainSize,
              keyId: keyId,
              displayName: display,
              plaintextCommitment: envelope['plaintext_commitment'] as String,
            )
          : canonicalAad(
              version: '1',
              algorithm: algorithm,
              caseId: envelopeCase,
              objectId: objectId,
              mime: mime,
              plaintextSize: plainSize,
              plaintextSha256: envelope['plaintext_sha256'] as String,
            ));
      final List<int> plainBytes;
      try {
        plainBytes = await _aes.decrypt(
          SecretBox(
            ciphertext.sublist(0, ciphertext.length - 16),
            nonce: b64uDecode(envelope['nonce'] as String),
            mac: Mac(ciphertext.sublist(ciphertext.length - 16)),
          ),
          secretKey: SecretKey(dekBytes),
          aad: aad,
        );
      } on SecretBoxAuthenticationError {
        throw VaultException(
          'authentication_failed',
          'Ciphertext, tag, nonce or associated data is invalid.',
        );
      }
      final plain = Uint8List.fromList(plainBytes);
      if (plain.length != plainSize) {
        throw VaultException(
          'authentication_failed',
          'Plaintext size does not match authenticated metadata.',
        );
      }
      if (v == version) {
        final commitKey = await _hkdfKey(SecretKey(dekBytes), _plaintextCommitInfo);
        final expected = hex(
          (await _hmac.calculateMac(plain, secretKey: commitKey)).bytes,
        );
        if (expected != envelope['plaintext_commitment']) {
          throw VaultException(
            'authentication_failed',
            'Plaintext commitment does not match authenticated metadata.',
          );
        }
      } else {
        final plainSha = hex((await _sha256.hash(plain)).bytes);
        if (plainSha != envelope['plaintext_sha256']) {
          throw VaultException(
            'authentication_failed',
            'Plaintext digest does not match authenticated metadata.',
          );
        }
      }
      return plain;
    } on VaultException {
      rethrow;
    } catch (_) {
      throw VaultException('decryption_failed', 'Evidence could not be decrypted.');
    }
  }

  static Uint8List _decodeAuthorityKey(String value) {
    var raw = value.trim();
    if (raw.contains('BEGIN PUBLIC KEY')) {
      final body = raw
          .replaceAll('-----BEGIN PUBLIC KEY-----', '')
          .replaceAll('-----END PUBLIC KEY-----', '')
          .replaceAll(RegExp(r'\s+'), '');
      final der = Uint8List.fromList(base64Decode(body));
      const prefix = [
        0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65,
        0x70, 0x03, 0x21, 0x00,
      ];
      if (der.length != 44) {
        throw VaultException('registry_authority_invalid', 'Invalid authority key.');
      }
      for (var i = 0; i < prefix.length; i++) {
        if (der[i] != prefix[i]) {
          throw VaultException('registry_authority_invalid', 'Invalid authority key.');
        }
      }
      return Uint8List.fromList(der.sublist(12));
    }
    if (RegExp(r'^[A-Za-z0-9_-]{43}$').hasMatch(raw)) {
      final key = b64uDecode(raw);
      if (key.length == 32) return key;
    }
    if (RegExp(r'^[A-Za-z0-9+/]{43}=').hasMatch(raw)) {
      final key = base64Decode(raw);
      if (key.length == 32) return Uint8List.fromList(key);
    }
    throw VaultException('registry_authority_invalid', 'Invalid authority key.');
  }

  static DateTime _parseTime(Object? value) {
    if (value is! String || value.isEmpty) {
      throw VaultException('invalid_validity', 'Missing validity timestamp.');
    }
    final parsed = DateTime.tryParse(value);
    if (parsed == null) {
      throw VaultException('invalid_validity', 'Invalid validity timestamp.');
    }
    return parsed.toUtc();
  }

  /// Verifies a signed recipient certificate with the pinned Ed25519 authority key.
  static Future<Map<String, dynamic>> verifyCertificate(
    Map<String, dynamic> certificate, {
    required String authorityPublicKey,
    String? expectedAuthorityKeyId,
    DateTime? now,
  }) async {
    final allowed = {..._certificateFields, 'signature'};
    if (certificate.keys.toSet().difference(allowed).isNotEmpty ||
        allowed.difference(certificate.keys.toSet()).isNotEmpty) {
      throw VaultException('invalid_certificate', 'Certificate fields do not match the format.');
    }
    if (certificate['v'] != certificateVersion) {
      throw VaultException('unsupported_certificate_version', 'Unsupported certificate version.');
    }
    if (expectedAuthorityKeyId != null &&
        certificate['authority_key_id'] != expectedAuthorityKeyId) {
      throw VaultException('authority_mismatch', 'Certificate was issued by another authority.');
    }
    if (certificate['algorithm'] != 'X25519') {
      throw VaultException('unsupported_key_algorithm', 'Recipient key algorithm is not X25519.');
    }
    final keyVersion = certificate['key_version'];
    if (keyVersion is! int || keyVersion < 1) {
      throw VaultException('invalid_key_version', 'Invalid key version.');
    }
    final status = certificate['status'];
    if (status != 'active' && status != 'revoked') {
      throw VaultException('invalid_status', 'Unknown certificate status.');
    }
    final pubRaw = b64uDecode(certificate['public_key'] as String);
    if (pubRaw.length != 32) {
      throw VaultException('invalid_public_key', 'Recipient public key is invalid.');
    }
    final canonical = <String, dynamic>{
      for (final field in _certificateFields) field: certificate[field],
    };
    final message = utf8.encode(jsonEncode(canonical));
    final signature = b64uDecode(certificate['signature'] as String);
    if (signature.length != 64) {
      throw VaultException('invalid_signature_encoding', 'Invalid signature encoding.');
    }
    bool valid;
    try {
      final authority = _decodeAuthorityKey(authorityPublicKey);
      valid = await _ed25519.verify(
        message,
        signature: Signature(
          signature,
          publicKey: SimplePublicKey(authority, type: KeyPairType.ed25519),
        ),
      );
    } catch (_) {
      throw VaultException('invalid_signature', 'Certificate signature is not valid.');
    }
    if (!valid) {
      throw VaultException('invalid_signature', 'Certificate signature is not valid.');
    }
    final notBefore = _parseTime(certificate['not_before']);
    final notAfter = _parseTime(certificate['not_after']);
    if (!notAfter.isAfter(notBefore)) {
      throw VaultException('invalid_validity', 'Certificate validity period is empty.');
    }
    final checkNow = (now ?? DateTime.now()).toUtc();
    if (checkNow.isBefore(notBefore)) {
      throw VaultException('not_yet_valid', 'Certificate is not valid yet.');
    }
    if (checkNow.isAfter(notAfter)) {
      throw VaultException('certificate_expired', 'Certificate has expired.');
    }
    if (status == 'revoked') {
      throw VaultException('certificate_revoked', 'Recipient key has been revoked.');
    }
    final recipientId = certificate['recipient_id'];
    final keyId = certificate['key_id'];
    if (recipientId is! String || recipientId.isEmpty) {
      throw VaultException('invalid_certificate', 'Recipient id is required.');
    }
    if (keyId is! String || keyId.isEmpty) {
      throw VaultException('invalid_certificate', 'Key id is required.');
    }
    return certificate;
  }

  /// Verifies every certificate in the server's recipient-key response before encryption.
  /// Rejects unauthenticated key replacement/rollback and returns updated pins to remember.
  static Future<
      ({
        List<VaultRecipient> recipients,
        Map<String, VaultKeyPin> pins,
      })> verifyRecipients(
    Map<String, dynamic> body, {
    required String authorityPublicKey,
    String? expectedAuthorityKeyId,
    Map<String, VaultKeyPin> pins = const {},
    DateTime? now,
  }) async {
    if (authorityPublicKey.trim().isEmpty) {
      throw VaultException(
        'registry_authority_unavailable',
        'Registry authority public key is not provisioned; encryption is disabled.',
      );
    }
    final list = body['recipients'];
    if (list is! List || list.isEmpty) {
      throw VaultException('recipient_keys_unavailable', 'No recipient keys are available.');
    }
    final out = <VaultRecipient>[];
    final updated = <String, VaultKeyPin>{...pins};
    for (final raw in list) {
      if (raw is! Map) {
        throw VaultException('invalid_certificate', 'Malformed recipient record.');
      }
      final item = _asMap(raw);
      final certRaw = item['certificate'];
      if (certRaw is! Map) {
        throw VaultException('certificate_missing', 'Recipient key has no signed certificate.');
      }
      final cert = await verifyCertificate(
        _asMap(certRaw),
        authorityPublicKey: authorityPublicKey,
        expectedAuthorityKeyId: expectedAuthorityKeyId,
        now: now,
      );
      if (cert['recipient_id'] != item['recipient_id'] ||
          cert['key_id'] != item['key_id'] ||
          cert['public_key'] != item['public_key']) {
        throw VaultException(
          'certificate_field_mismatch',
          'Response fields do not match the signed certificate.',
        );
      }
      if (item.containsKey('key_version') &&
          item['key_version'] != cert['key_version']) {
        throw VaultException(
          'certificate_field_mismatch',
          'Key version does not match the signed certificate.',
        );
      }
      final rid = cert['recipient_id'] as String;
      final kid = cert['key_id'] as String;
      final ver = cert['key_version'] as int;
      final pin = updated[rid];
      if (pin != null) {
        if (pin.keyId == kid && ver != pin.keyVersion) {
          throw VaultException('invalid_key_version', 'Key version changed without rotation.');
        }
        if (ver < pin.keyVersion) {
          throw VaultException('key_rollback_rejected', 'Recipient key version rolled back.');
        }
        if (kid != pin.keyId) {
          if (ver <= pin.keyVersion || cert['rotated_from'] != pin.keyId) {
            throw VaultException(
              'unauthenticated_key_replacement',
              'Recipient key changed without an authenticated rotation.',
            );
          }
        }
      }
      updated[rid] = (keyId: kid, keyVersion: ver);
      out.add(VaultRecipient(
        rid,
        kid,
        cert['public_key'] as String,
        keyVersion: ver,
      ));
    }
    return (recipients: out, pins: updated);
  }

  /// Parses the server's recipient-key response without verification (kept for UI/diagnostics only).
  /// Never use for encryption; call [verifyRecipients] instead.
  static List<VaultRecipient> parseRecipients(Map<String, dynamic> body) {
    final list = body['recipients'];
    if (list is! List) return const [];
    return [
      for (final item in list.cast<Map>())
        VaultRecipient(
          item['recipient_id'] as String,
          item['key_id'] as String,
          item['public_key'] as String,
          keyVersion: (item['key_version'] as num?)?.toInt() ?? 1,
        ),
    ];
  }
}
