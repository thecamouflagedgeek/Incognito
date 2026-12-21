import 'dart:convert';

import 'api_client.dart';
import 'signals.dart';
import 'zk_prover.dart';

/// Explicit opt-in for the non-cryptographic offline demonstration only.
const demoAllowMultipleReports = bool.fromEnvironment(
  'DEMO_ALLOW_MULTIPLE_REPORTS',
  defaultValue: false,
);

class NotEnrolled implements Exception {
  @override
  String toString() => 'This phone is not enrolled yet.';
}

/// The ZK half of the reporter journey: enrol once, then attach a membership proof to each report and
/// challenge. Payloads are serialized exactly once and the proof is bound to that string.
class ReporterZk {
  ReporterZk(this._api, this._prover);
  final IncognitoApi _api;
  final ZkProver _prover;

  bool get repeatDemo => demoAllowMultipleReports &&
      const String.fromEnvironment('ZK_PROVER') == 'offline' &&
      _prover is OfflineProver;

  void _checkMode(Json response) {
    final expected = _prover is OfflineProver ? 'offline' : 'live';
    if (response['chain_mode'] != expected) throw ApiFailure('mode_mismatch');
  }

  Future<Json> _group() async {
    final group = await _api.group();
    _checkMode(group);
    return group;
  }

  // Only the commitment leaves this device. Never forward an invite to a mismatched demo.
  Future<void> enroll(String enrollCode) async {
    await _group();
    await _api.enroll(await _prover.commitment(), enrollCode);
  }

  String _payload(Map<String, Object?> fields, Json scope) {
    _checkMode(scope);
    if (_prover is OfflineProver) return jsonEncode(fields);
    final ticket = scope['client_nonce'];
    if (ticket is! String || ticket.isEmpty) throw ApiFailure('proof_expired');
    return jsonEncode({...fields, 'client_nonce': ticket});
  }

  Future<bool> isEnrolled() async {
    final members = List<String>.from((await _group())['members'] as List);
    return members.contains(await _prover.commitment());
  }

  Future<Json> _proof(
    String payload,
    String scopeArgument, {
    bool report = false,
  }) async {
    final group = await _group();
    final members = List<String>.from(group['members'] as List);
    if (!members.contains(await _prover.commitment())) throw NotEnrolled();
    final prover = _prover;
    if (report && repeatDemo && prover is OfflineProver) {
      return prover.prove(
        members: members,
        onchainRoot: group['onchain_root'] as String,
        message: messageText(payload),
        scope: scopeArgument,
        demoReportNonce: true,
      );
    }
    return _prover.prove(
      members: members,
      onchainRoot: group['onchain_root'] as String,
      message: messageText(payload),
      scope: scopeArgument,
    );
  }

  /// POST /reports. Returns {case_id, case_token, status, proof_tx, explorer_url}.
  Future<Json> submitReport(Map<String, Object?> report) async {
    final scope = await _api.complaintScope();
    final payload = _payload(report, scope);
    final receipt = await _api.submitReport(
      payload,
      await _proof(payload, scope['sdk_argument'] as String, report: true),
    );
    if (_prover is! OfflineProver &&
        (receipt['verification'] != 'verified' ||
            !RegExp(r'^0x[0-9a-fA-F]{64}$').hasMatch(receipt['proof_tx'] as String? ?? ''))) {
      throw ApiFailure('verification_unavailable');
    }
    return receipt;
  }

  /// POST /reports/{id}/challenge with a proof scoped to (case, member): one challenge per member per case.
  Future<Json> challenge(
    String caseId,
    String caseToken,
    Map<String, Object?> challenge,
  ) async {
    final scope = await _api.challengeScope(caseId, challenge['member_id']! as String);
    final payload = _payload(challenge, scope);
    return _api.challenge(
      caseId,
      caseToken,
      payload,
      await _proof(payload, scope['sdk_argument'] as String),
    );
  }
}
