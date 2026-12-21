import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:intl/intl.dart';

import '../data/repository.dart';
import '../privacy/detector.dart';
import '../features/story/story_state.dart';
import 'api_client.dart';
import 'evidence_vault.dart';
import 'reporter_zk.dart';
import 'secret_store.dart';

const _statusLabels = {
  'submitted': 'Submitted',
  'committee_assigned': 'Committee assigned',
  'investigating': 'Under investigation',
  'resolved': 'Resolved',
  'closed': 'Closed',
};

const _outcomeLabels = {
  'substantiated': 'Substantiated',
  'partially_substantiated': 'Partially substantiated',
  'not_substantiated': 'Not substantiated',
  'resolved_informally': 'Resolved informally',
};

const _challengeLabels = {
  'pending_review': 'Submitted · independent review pending',
  'upheld': 'Upheld · member replaced',
  'rejected': 'Reviewed · assignment maintained',
};

const _eventTitles = {
  'complaint_submitted': 'Report recorded',
  'evidence_sealed': 'Evidence sealed',
  'case_classified': 'Case classified',
  'severity_assessed': 'Severity assessed',
  'committee_assigned': 'Committee assigned',
  'challenge_filed': 'Challenge submitted',
  'challenge_decided': 'Challenge decided',
  'member_replaced': 'Committee member replaced',
  'access_revoked': 'Access revoked',
  'witness_quorum_started': 'Witnesses invited',
  'witness_response_recorded': 'Witness response recorded',
  'inbox_message': 'Message exchanged',
  'notice_sent': 'Notice sent',
  'status_changed': 'Status changed',
  'resolution_recorded': 'Resolution recorded',
  'export_generated': 'Evidence package exported',
  'evidence_viewed': 'Evidence opened by staff',
  'reflection_recorded': 'Feedback received',
};

final _chainName = chainText('Polygon', 'the offline test chain');

final _verifyStates = {
  'verified': 'Verified on $_chainName',
  'pending_anchor': 'Sealed, waiting for the next anchor on $_chainName',
  'tampered': 'Verification failed: record was altered',
  'chain_broken': 'Verification failed: an earlier record changed',
  'anchor_mismatch': 'Verification failed: does not match $_chainName',
};

/// Validates evidence type from its bytes and extension. Never trusts a client-supplied MIME type:
/// the declared type is derived from the actual content signature and must match the extension.
String detectEvidenceMime(Uint8List bytes, String name) {
  final lower = name.toLowerCase();
  final ext = lower.contains('.') ? lower.split('.').last : '';
  String? sniffed;
  if (bytes.length >= 3 &&
      bytes[0] == 0xFF &&
      bytes[1] == 0xD8 &&
      bytes[2] == 0xFF) {
    sniffed = 'image/jpeg';
  } else if (bytes.length >= 8 &&
      bytes[0] == 0x89 &&
      bytes[1] == 0x50 &&
      bytes[2] == 0x4E &&
      bytes[3] == 0x47 &&
      bytes[4] == 0x0D &&
      bytes[5] == 0x0A &&
      bytes[6] == 0x1A &&
      bytes[7] == 0x0A) {
    sniffed = 'image/png';
  } else if (bytes.length >= 5 &&
      String.fromCharCodes(bytes.sublist(0, 5)) == '%PDF-') {
    sniffed = 'application/pdf';
  } else if (bytes.isNotEmpty) {
    try {
      utf8.decode(bytes);
      if (!bytes.contains(0)) sniffed = 'text/plain';
    } on FormatException {
      sniffed = null;
    }
  }
  const allowedExt = {
    'image/jpeg': ['jpg', 'jpeg'],
    'image/png': ['png'],
    'application/pdf': ['pdf'],
    'text/plain': ['txt'],
  };
  if (sniffed == null || !(allowedExt[sniffed]?.contains(ext) ?? false)) {
    throw ApiFailure('unsupported_type');
  }
  return sniffed;
}

/// EmployeeRepository over shared/api-contract.yaml. Drop-in for DemoRepository; see [liveRepositoryProvider].
class LiveRepository implements EmployeeRepository, StoryReportRepository {
  LiveRepository(this._api, this._zk, this._vault);
  final IncognitoApi _api;
  final ReporterZk _zk;
  final CaseVault _vault;
  final _committees = <String, List<Json>>{};
  // Pinned recipient key ids/versions seen this session: rejects unauthenticated replacement/rollback.
  final Map<String, VaultKeyPin> _recipientKeyPins = {};

  Future<String> _token(String caseId) async {
    final token = await _vault.token(caseId);
    if (token == null) throw ApiFailure('case_not_found');
    return token;
  }

  Future<Report> _load(String caseId, String token) async {
    final view = await _api.report(caseId, token);
    final messages = await _api.messages(caseId, token);
    final committee = List<Json>.from(view['committee'] as List);
    _committees[caseId] = committee;
    final names = {for (final m in committee) m['member_id']: m['name']};
    final incident = view['incident_date'] as String?;
    final report = Report(
      id: caseId,
      category: view['category'] as String,
      title: view['title'] as String,
      description: view['description'] as String,
      date: DateTime.parse(incident ?? view['created_at'] as String),
      dateIsIncident: incident != null,
      files: [
        for (final e in view['evidence'] as List) (e as Json)['name'] as String,
      ],
      evidence: [
        for (final e in (view['evidence'] as List).cast<Json>())
          EvidenceRef(
            e['evidence_id'] as String,
            e['name'] as String,
            e['mime'] as String,
            (e['size'] as num).toInt(),
            e['sha256'] as String,
            encrypted: e['encrypted'] as bool? ?? false,
            vaultVersion: e['vault_version'] as int?,
          ),
      ],
      suggestedCategories: List<String>.from(view['categories'] as List),
      committee: [
        for (final m in committee)
          CommitteeMember(
            m['member_id'] as String,
            m['name'] as String,
            m['role'] as String,
          ),
      ],
    );
    report.status = _statusLabels[view['status']] ?? view['status'] as String;
    final resolution = view['resolution'] as Json?;
    if (resolution != null) {
      report.resolutionOutcome =
          _outcomeLabels[resolution['outcome']] ??
          resolution['outcome'] as String;
      report.resolutionActions = List<String>.from(
        resolution['actions'] as List,
      );
    }
    report.reflectionSubmitted = view['reflection_submitted'] as bool? ?? false;
    for (final c in (view['challenges'] as List).cast<Json>()) {
      report.challenges.add(
        Challenge(
          names[c['member_id']] ?? c['member_id'] as String,
          c['reason'] as String,
          '',
          status: _challengeLabels[c['status']] ?? c['status'] as String,
        ),
      );
    }
    report.messages
      ..clear()
      ..addAll([
        for (final m in messages.cast<Json>())
          Note(
            m['sender'] == 'you' ? 'You' : 'Investigation team',
            m['text'] as String,
            DateTime.parse(m['at'] as String).toLocal(),
          ),
      ]);
    return report;
  }

  @override
  Future<List<Report>> reports() async {
    final tokens = await _vault.tokens();
    final out = <Report>[];
    for (final entry in tokens.entries) {
      try {
        out.add(await _load(entry.key, entry.value));
      } on ApiFailure catch (e) {
        if (e.reason != 'case_not_found') rethrow;
      }
    }
    return out.reversed.toList();
  }

  Future<Report> _submit(
    Map<String, Object?> payload,
    Iterable<({String path, String name})> files, {
    Map<String, String>? reviewedHashes,
  }) async {
    if (reviewedHashes != null) {
      for (final f in files) {
        if (!reviewedHashes.containsKey(f.path) || !await File(f.path).exists()) {
          throw ApiFailure('evidence_changed');
        }
      }
    }
    late Json created;
    try {
      created = await _zk.submitReport({
        ...payload,
        'client_nonce': randomNonce(),
      });
    } on ApiFailure catch (e) {
      if (_zk.repeatDemo &&
          e.status == 422 &&
          e.reason == 'claim_integrity' &&
          e.flags.contains('duplicate_content') &&
          files.isEmpty) {
        // Only recover a report this phone already holds a case token for.
        // Never rewrite the narrative or claim a second case was created.
        for (final existing in await reports()) {
          if (existing.title == payload['title'] &&
              existing.description == payload['description'] &&
              existing.category == payload['category'] &&
              existing.suggestedCategories.join('|') ==
                  (payload['categories'] as List).join('|') &&
              (payload['incident_date'] == null
                  ? !existing.dateIsIncident
                  : existing.dateIsIncident &&
                        DateFormat('yyyy-MM-dd').format(existing.date) ==
                            payload['incident_date'])) {
            existing.alreadySubmitted = true;
            return existing;
          }
        }
      }
      rethrow;
    }
    final caseId = created['case_id'] as String,
        token = created['case_token'] as String;
    await _vault.add(caseId, token);
    if (files.isNotEmpty) {
      // Encrypt each evidence file on this device before any bytes leave it.
      final keyResponse = await _api.vaultRecipientKeys(caseId, token);
      final verified = await EvidenceVault.verifyRecipients(
        keyResponse,
        authorityPublicKey: EvidenceVault.pinnedAuthorityPublicKey,
        expectedAuthorityKeyId: EvidenceVault.pinnedAuthorityKeyId.isEmpty
            ? null
            : EvidenceVault.pinnedAuthorityKeyId,
        pins: _recipientKeyPins,
      );
      final recipients = verified.recipients;
      if (recipients.isEmpty) {
        throw ApiFailure('recipient_keys_unavailable');
      }
      _recipientKeyPins.addAll(verified.pins);
      for (final f in files) {
        final file = File(f.path);
        if (!await file.exists() || await file.length() > 20 * 1024 * 1024) {
          throw ApiFailure('evidence_changed');
        }
        final plaintext = await file.readAsBytes();
        if (reviewedHashes != null && reviewedHashes[f.path] != evidenceDigest(plaintext)) {
          throw ApiFailure('evidence_changed');
        }
        final mime = detectEvidenceMime(plaintext, f.name);
        final encrypted = await EvidenceVault.encryptEvidence(
          plaintext: plaintext,
          caseId: caseId,
          mime: mime,
          recipients: recipients,
          displayName: f.name,
          evidenceId: EvidenceVault.newEvidenceId(),
        );
        await _api.uploadVaultEvidence(
          caseId,
          token,
          jsonEncode(encrypted.envelope),
          encrypted.ciphertext,
          'ciphertext.bin',
        );
      }
    }
    return _load(caseId, token);
  }

  /// [files] are file paths. (CreateReportScreen currently passes names; pass `f.path ?? f.name` to upload.)
  @override
  Future<Report> submit(
    String category,
    String title,
    String description,
    DateTime date,
    List<String> files, {
    Map<String, String>? reviewedHashes,
  }) => _submit(
    {
      'category': category,
      'categories': [category],
      'title': title,
      'description': description,
      'incident_date': DateFormat('yyyy-MM-dd').format(date),
    },
    [for (final (i, p) in files.indexed)
      (path: p, name: reviewedHashes == null ? p.replaceAll(r'\', '/').split('/').last : neutralName(p, i))],
    reviewedHashes: reviewedHashes,
  );

  @override
  Future<Report> submitStory(StorySubmission submission) => _submit(
    {
      'category': submission.suggestedCategories.isEmpty
          ? 'Uncertain'
          : submission.suggestedCategories.first,
      'categories': submission.suggestedCategories,
      'title': 'Your story',
      'description': submission.narrative,
      'incident_date': null,
    },
    [
      for (final a in submission.attachments)
        if (a.path != null) (path: a.path!, name: a.name),
    ],
    reviewedHashes: submission.reviewedHashes,
  );

  /// Reflect & Reform: anonymous, structured feedback once the case is resolved (no free text).
  Future<void> reflect(
    Report report, {
    required int fairness,
    required bool feltSafe,
    required bool wouldReportAgain,
  }) async {
    await _api.reflect(
      report.id,
      await _token(report.id),
      fairness,
      feltSafe,
      wouldReportAgain,
    );
    report.reflectionSubmitted = true;
  }

  /// Category suggestions from the server's classifier (stateless; nothing stored).
  Future<List<ClassificationSuggestion>> suggest(String narrative) async {
    final out = await _api.classify(narrative);
    return [
      for (final s in (out['suggestions'] as List).cast<Json>())
        ClassificationSuggestion(
          s['category'] as String,
          'Suggested from the words you used (match strength ${((s['score'] as num) * 100).round()}%). '
          'A routing aid for you to accept or ignore, not a finding.',
        ),
    ];
  }

  /// Re-reads a case into [report] in place (new investigator messages, challenge outcomes, committee changes).
  Future<void> refresh(Report report) async {
    final fresh = await _load(report.id, await _token(report.id));
    report.status = fresh.status;
    report.resolutionOutcome = fresh.resolutionOutcome;
    report.resolutionActions = fresh.resolutionActions;
    report.reflectionSubmitted = fresh.reflectionSubmitted;
    report.messages
      ..clear()
      ..addAll(fresh.messages);
    report.challenges
      ..clear()
      ..addAll(fresh.challenges);
    report.committee
      ..clear()
      ..addAll(fresh.committee);
  }

  /// [member] is the committee member's display name (or id) as shown by ChallengeScreen.
  @override
  Future<void> challenge(
    Report report,
    String member,
    String reason,
    String explanation,
  ) async {
    final token = await _token(report.id);
    if (!_committees.containsKey(report.id)) await _load(report.id, token);
    final match = _committees[report.id]!.where(
      (m) => m['name'] == member || m['member_id'] == member,
    );
    if (match.isEmpty) throw ApiFailure('unknown_member');
    await _zk.challenge(report.id, token, {
      'member_id': match.first['member_id'],
      'reason': reason,
      'explanation': explanation,
      'client_nonce': randomNonce(),
    });
    try {
      await refresh(report);
    } catch (_) {
      report.challenges.add(
        Challenge(
          member,
          reason,
          explanation,
          status: _challengeLabels['pending_review']!,
        ),
      );
      report.status = 'Under challenge';
    }
  }

  @override
  Future<void> send(Report report, String text) async {
    final token = await _token(report.id);
    await _api.sendMessage(report.id, token, text);
    try {
      await refresh(report);
    } catch (_) {
      report.messages.add(Note('You', text));
    }
  }

  @override
  Future<List<Invitation>> invitations() async {
    final code = await _vault.witnessCode();
    if (code == null) return [];
    return [
      for (final i in (await _api.invitations(code)).cast<Json>())
        Invitation(i['invitation_id'] as String, i['context'] as String)
          ..response = i['response'] as String?,
    ];
  }

  /// Accepts the UI's labels ("Accepted — demo") or the contract values (accept | decline).
  @override
  Future<void> respond(Invitation invitation, String response) async {
    final code = await _vault.witnessCode();
    if (code == null) throw ApiFailure('missing_witness_code');
    final value = response.toLowerCase().startsWith('accept')
        ? 'accept'
        : 'decline';
    final out = await _api.respond(code, invitation.id, value);
    invitation.response = out['response'] as String;
  }

  @override
  Future<Uint8List> evidenceFile(Report report, EvidenceRef item) async => Uint8List.fromList(
    await _api.evidenceFile(report.id, await _token(report.id), item.id),
  );

  @override
  Future<List<AuditEvent>> audit(Report report) async {
    final token = await _token(report.id);
    final verification = await _api.verify(report.id, token);
    final receipts = {
      for (final r in (await _api.receipts(report.id, token)).cast<Json>())
        r['seq']: r,
    };
    return [
      for (final e in (verification['events'] as List).cast<Json>())
        AuditEvent(
          _eventTitles[e['event_type']] ?? e['event_type'] as String,
          _detail(e, receipts[e['seq']]),
          (receipts[e['seq']]?['entry_hash'] as String?) ?? '#${e['seq']}',
          _verifyStates[e['status']] ?? e['status'] as String,
        ),
    ];
  }

  String _detail(Json event, Json? receipt) {
    final at = event['at'] as String? ?? '';
    final tx = receipt?['anchor_tx'] as String?;
    if (tx == null) return 'Sealed $at. Not yet anchored.';
    if (offlineChain) return 'Sealed $at. Anchored on the offline test chain (no public transaction).';
    final url = receipt!['explorer_url'] as String?;
    return 'Sealed $at. Anchored on Polygon Amoy in tx ${tx.substring(0, 10)}…${url == null ? '' : '\n$url'}';
  }
}
