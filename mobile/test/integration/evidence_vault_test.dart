import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:cryptography/cryptography.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:mobile/integration/evidence_vault.dart';
import 'package:mobile/integration/secret_store.dart';

Uint8List bytesFrom(String s) => Uint8List.fromList(utf8.encode(s));

Future<String> sha256Hex(List<int> data) async {
  final digest = await Sha256().hash(data);
  return digest.bytes
      .map((b) => b.toRadixString(16).padLeft(2, '0'))
      .join();
}

Future<void> expectCode(
  Future<void> Function() action,
  String code,
) async {
  await expectLater(
    action,
    throwsA(isA<VaultException>().having((e) => e.code, 'code', code)),
  );
}

void main() {
  late String recipientPriv;
  late VaultRecipient recipient;
  late Map<String, dynamic> fixture;

  setUpAll(() async {
    final seed = bytesFrom('0123456789abcdef0123456789abcdef');
    final pair = await X25519().newKeyPairFromSeed(seed);
    final pub = await pair.extractPublicKey();
    recipientPriv = EvidenceVault.b64u(seed);
    recipient = VaultRecipient(
      'usr_elena',
      'recipient-usr_elena-1',
      EvidenceVault.b64u(pub.bytes),
    );
    final file = File('../shared/security_test_vectors.json');
    fixture = jsonDecode(await file.readAsString()) as Map<String, dynamic>;
  });

  test('encrypts v2 locally and decrypts only with the recipient key and context',
      () async {
    final plaintext = bytesFrom('salary review notes - confidential evidence');
    final out = await EvidenceVault.encryptEvidence(
      plaintext: plaintext,
      caseId: 'INC-TEST-1',
      mime: 'text/plain',
      recipients: [recipient],
      displayName: '../../evil/path.txt',
    );
    expect(out.envelope['format'], EvidenceVault.format);
    expect(out.envelope['version'], 2);
    expect(out.envelope['algorithm'], 'AES-256-GCM');
    expect(out.envelope['display_name'], 'path.txt');
    expect(out.envelope['plaintext_size'], plaintext.length);
    expect(out.envelope['evidence_id'], matches(RegExp(r'^EVD-[A-Za-z0-9]{4,32}$')));
    expect(out.envelope['plaintext_commitment'], matches(RegExp(r'^[0-9a-f]{64}$')));
    expect(out.envelope.containsKey('plaintext_sha256'), isFalse);
    expect((out.envelope['key_grants'] as List).first['key_version'], 1);
    expect(out.ciphertext.length, plaintext.length + 16);
    expect(
      utf8.decode(out.ciphertext, allowMalformed: true),
      isNot(contains('salary review')),
    );

    final evidenceId = out.envelope['evidence_id'] as String;
    final decrypted = await EvidenceVault.decryptEvidence(
      envelope: out.envelope,
      ciphertext: out.ciphertext,
      recipientId: 'usr_elena',
      privateKey: recipientPriv,
      expectedCaseId: 'INC-TEST-1',
      expectedEvidenceId: evidenceId,
    );
    expect(decrypted, plaintext);
  });

  test('uses a fresh nonce, DEK id and evidence id for every encryption', () async {
    final plaintext = bytesFrom('same evidence bytes');
    final a = await EvidenceVault.encryptEvidence(
      plaintext: plaintext,
      caseId: 'INC-1',
      mime: 'text/plain',
      recipients: [recipient],
    );
    final b = await EvidenceVault.encryptEvidence(
      plaintext: plaintext,
      caseId: 'INC-1',
      mime: 'text/plain',
      recipients: [recipient],
    );
    expect(a.envelope['nonce'], isNot(b.envelope['nonce']));
    expect(a.envelope['key_id'], isNot(b.envelope['key_id']));
    expect(a.envelope['evidence_id'], isNot(b.envelope['evidence_id']));
    expect(a.ciphertext, isNot(b.ciphertext));
  });

  test('rejects context mismatch and all metadata tampering', () async {
    final plaintext = bytesFrom('integrity protected');
    final out = await EvidenceVault.encryptEvidence(
      plaintext: plaintext,
      caseId: 'INC-1',
      mime: 'text/plain',
      recipients: [recipient],
      displayName: 'note.txt',
      evidenceId: 'EVD-ABC12345',
    );
    Future<Uint8List> decrypt(
      Map<String, dynamic> env, {
      Uint8List? ct,
      String? caseId = 'INC-1',
      String? evidenceId = 'EVD-ABC12345',
    }) =>
        EvidenceVault.decryptEvidence(
          envelope: env,
          ciphertext: ct ?? out.ciphertext,
          recipientId: 'usr_elena',
          privateKey: recipientPriv,
          expectedCaseId: caseId,
          expectedEvidenceId: evidenceId,
        );

    await expectCode(() => decrypt(out.envelope, caseId: null), 'context_required');
    await expectCode(() => decrypt(out.envelope, caseId: 'INC-2'), 'case_mismatch');
    await expectCode(
        () => decrypt(out.envelope, evidenceId: 'EVD-OTHER99'), 'evidence_mismatch');

    // Modified ciphertext byte with the original fingerprint -> hash mismatch.
    final ct = Uint8List.fromList(out.ciphertext);
    ct[0] ^= 0x01;
    await expectCode(() => decrypt(out.envelope, ct: ct), 'ciphertext_hash_mismatch');

    // Modified tag with recomputed fingerprint -> AES-GCM authentication fails.
    final tagCt = Uint8List.fromList(out.ciphertext);
    tagCt[tagCt.length - 1] ^= 0x01;
    final forgedTag = Map<String, dynamic>.from(out.envelope)
      ..['ciphertext_sha256'] = await sha256Hex(tagCt);
    await expectCode(() => decrypt(forgedTag, ct: tagCt), 'authentication_failed');

    for (final change in <Map<String, dynamic>>[
      {'key_id': 'dek-forged'},
      {'display_name': 'other.txt'},
      {'object_id': 'f' * 32},
      {'mime': 'application/pdf'},
      {'plaintext_size': plaintext.length + 1},
      {'plaintext_commitment': '0' * 64},
    ]) {
      final bad = Map<String, dynamic>.from(out.envelope)..addAll(change);
      await expectCode(() => decrypt(bad), 'authentication_failed');
    }

    // Altered nonce and unsupported version.
    final badNonce = Map<String, dynamic>.from(out.envelope)
      ..['nonce'] = EvidenceVault.b64u(randomBytes(12));
    await expectCode(() => decrypt(badNonce), 'authentication_failed');
    final badVersion = Map<String, dynamic>.from(out.envelope)..['version'] = 99;
    await expectCode(() => decrypt(badVersion), 'unsupported_version');

    // Wrong private key and missing grant for another recipient.
    await expectCode(
      () => EvidenceVault.decryptEvidence(
        envelope: out.envelope,
        ciphertext: out.ciphertext,
        recipientId: 'usr_elena',
        privateKey: EvidenceVault.b64u(randomBytes(32)),
        expectedCaseId: 'INC-1',
        expectedEvidenceId: 'EVD-ABC12345',
      ),
      'key_unwrap_failed',
    );
    await expectCode(
      () => EvidenceVault.decryptEvidence(
        envelope: out.envelope,
        ciphertext: out.ciphertext,
        recipientId: 'usr_other',
        privateKey: recipientPriv,
        expectedCaseId: 'INC-1',
        expectedEvidenceId: 'EVD-ABC12345',
      ),
      'no_key_grant',
    );
  });

  test('cross-language: decrypts a real Python-generated v2 vector', () async {
    final rec = fixture['recipient'] as Map<String, dynamic>;
    final vec = fixture['python_v2'] as Map<String, dynamic>;
    final plaintext = base64Decode(fixture['plaintext_b64'] as String);
    final decrypted = await EvidenceVault.decryptEvidence(
      envelope: Map<String, dynamic>.from(vec['envelope'] as Map),
      ciphertext: Uint8List.fromList(base64Decode(vec['ciphertext_b64'] as String)),
      recipientId: rec['recipient_id'] as String,
      privateKey: rec['private_key_b64url'] as String,
      expectedCaseId: vec['case_id'] as String,
      expectedEvidenceId: vec['evidence_id'] as String,
    );
    expect(decrypted, plaintext);
  });

  test('legacy v1 Python vector remains readable', () async {
    final rec = fixture['recipient'] as Map<String, dynamic>;
    final vec = fixture['python_v1'] as Map<String, dynamic>;
    final plaintext = base64Decode(fixture['plaintext_b64'] as String);
    final decrypted = await EvidenceVault.decryptEvidence(
      envelope: Map<String, dynamic>.from(vec['envelope'] as Map),
      ciphertext: Uint8List.fromList(base64Decode(vec['ciphertext_b64'] as String)),
      recipientId: rec['recipient_id'] as String,
      privateKey: rec['private_key_b64url'] as String,
    );
    expect(decrypted, plaintext);
  });

  test('verifies signed recipient certificates and rejects substitution', () async {
    final rec = fixture['recipient'] as Map<String, dynamic>;
    final authorityPem = fixture['authority_public_pem'] as String;
    final authorityRaw = fixture['authority_public_b64url'] as String;
    final certs = fixture['certificates'] as Map<String, dynamic>;
    final valid = Map<String, dynamic>.from(certs['valid'] as Map);
    final verified = await EvidenceVault.verifyCertificate(
      valid,
      authorityPublicKey: authorityPem,
      expectedAuthorityKeyId: fixture['authority_key_id'] as String,
    );
    expect(verified['recipient_id'], 'usr_elena');
    // Raw 32-byte authority key provisioned via --dart-define works equally.
    await EvidenceVault.verifyCertificate(
      valid,
      authorityPublicKey: authorityRaw,
      expectedAuthorityKeyId: fixture['authority_key_id'] as String,
    );

    // Exact audit attack: swap public key keeping the old signature.
    final swapped = Map<String, dynamic>.from(valid)
      ..['public_key'] = fixture['attacker_public_key_b64url'];
    await expectCode(
      () => EvidenceVault.verifyCertificate(swapped, authorityPublicKey: authorityPem),
      'invalid_signature',
    );
    // Attacker signature with a matching public key still fails the pinned authority.
    final attackerCert = Map<String, dynamic>.from(certs['attacker_signed'] as Map);
    await expectCode(
      () => EvidenceVault.verifyCertificate(attackerCert, authorityPublicKey: authorityPem),
      'invalid_signature',
    );
    // Expired, revoked and wrong-authority certs fail closed.
    await expectCode(
      () => EvidenceVault.verifyCertificate(
        Map<String, dynamic>.from(certs['expired'] as Map),
        authorityPublicKey: authorityPem,
      ),
      'certificate_expired',
    );
    await expectCode(
      () => EvidenceVault.verifyCertificate(
        Map<String, dynamic>.from(certs['revoked'] as Map),
        authorityPublicKey: authorityPem,
      ),
      'certificate_revoked',
    );
    await expectCode(
      () => EvidenceVault.verifyCertificate(valid, authorityPublicKey: authorityPem,
          expectedAuthorityKeyId: 'another-authority'),
      'authority_mismatch',
    );

    // Server response consistency: fields must match the signed certificate.
    final body = {
      'recipients': [
        {
          'recipient_id': rec['recipient_id'],
          'key_id': rec['key_id'],
          'key_version': rec['key_version'],
          'public_key': rec['public_key_b64url'],
          'certificate': valid,
        }
      ]
    };
    final result = await EvidenceVault.verifyRecipients(
      body,
      authorityPublicKey: authorityPem,
      expectedAuthorityKeyId: fixture['authority_key_id'] as String,
    );
    expect(result.recipients.single.publicKey, rec['public_key_b64url']);
    final forgedBody = {
      'recipients': [
        {
          'recipient_id': 'usr_elena',
          'key_id': 'recipient-usr_elena-1',
          'public_key': fixture['attacker_public_key_b64url'],
          'certificate': valid,
        }
      ]
    };
    await expectCode(
      () => EvidenceVault.verifyRecipients(forgedBody, authorityPublicKey: authorityPem),
      'certificate_field_mismatch',
    );
  });

  test('authenticated rotation accepted, unauthenticated replacement and rollback rejected',
      () async {
    final rec = fixture['recipient'] as Map<String, dynamic>;
    final authorityPem = fixture['authority_public_pem'] as String;
    final certs = fixture['certificates'] as Map<String, dynamic>;
    final valid = Map<String, dynamic>.from(certs['valid'] as Map);
    final rotated = Map<String, dynamic>.from(certs['rotated_v2'] as Map);
    final rogue = Map<String, dynamic>.from(certs['rogue_v2'] as Map);

    Map<String, dynamic> bodyFor(Map<String, dynamic> cert) => {
          'recipients': [
            {
              'recipient_id': cert['recipient_id'],
              'key_id': cert['key_id'],
              'key_version': cert['key_version'],
              'public_key': cert['public_key'],
              'certificate': cert,
            }
          ]
        };

    final first = await EvidenceVault.verifyRecipients(
      bodyFor(valid),
      authorityPublicKey: authorityPem,
      expectedAuthorityKeyId: fixture['authority_key_id'] as String,
    );
    expect(first.pins['usr_elena']!.keyVersion, 1);
    // Pinned v1 -> signed v2 with rotated_from v1 is accepted.
    final rotatedResult = await EvidenceVault.verifyRecipients(
      bodyFor(rotated),
      authorityPublicKey: authorityPem,
      expectedAuthorityKeyId: fixture['authority_key_id'] as String,
      pins: first.pins,
    );
    expect(rotatedResult.pins['usr_elena']!.keyVersion, 2);
    expect(rotatedResult.recipients.single.keyId, 'recipient-usr_elena-2');
    // Pinned v1 -> v2 claiming no valid previous key is rejected even though authority-signed.
    await expectCode(
      () => EvidenceVault.verifyRecipients(
        bodyFor(rogue),
        authorityPublicKey: authorityPem,
        expectedAuthorityKeyId: fixture['authority_key_id'] as String,
        pins: first.pins,
      ),
      'unauthenticated_key_replacement',
    );
    // Rollback to an older version is rejected.
    await expectCode(
      () => EvidenceVault.verifyRecipients(
        bodyFor(valid),
        authorityPublicKey: authorityPem,
        expectedAuthorityKeyId: fixture['authority_key_id'] as String,
        pins: rotatedResult.pins,
      ),
      'key_rollback_rejected',
    );
    // No provisioned authority key -> explicit fail-closed error.
    await expectCode(
      () => EvidenceVault.verifyRecipients(
        bodyFor(valid),
        authorityPublicKey: '',
      ),
      'registry_authority_unavailable',
    );
    expect(rec['recipient_id'], 'usr_elena');
  });
}
