import 'package:flutter_test/flutter_test.dart';
import 'package:mobile/integration/api_client.dart';
import 'package:mobile/integration/live_repository.dart';
import 'package:mobile/integration/reporter_zk.dart';
import 'package:mobile/integration/secret_store.dart';
import 'package:mobile/integration/zk_prover.dart';

class RetryApi extends IncognitoApi {
  RetryApi(this.member) : super('http://unused.invalid');
  final String member;
  int attempts = 0;
  @override
  Future<Json> group() async => {
    'chain_mode': 'offline',
    'members': [member],
    'onchain_root': '1',
  };
  @override
  Future<Json> complaintScope() async => {'chain_mode': 'offline', 'sdk_argument': 'complaint:demo'};
  @override
  Future<Json> submitReport(String payload, Json proof) async {
    if (++attempts > 1) {
      throw ApiFailure('claim_integrity', 422, ['duplicate_content']);
    }
    return {'case_id': 'INC-FIXTURE', 'case_token': 'fictional-token'};
  }

  @override
  Future<List<dynamic>> messages(String caseId, String token) async => [];
  @override
  Future<Json> report(String caseId, String token) async => {
    'committee': [],
    'category': 'Bullying',
    'categories': ['Bullying'],
    'title': 'Fictional retry',
    'description': 'A fictional workplace scenario.',
    'incident_date': '2026-10-11',
    'created_at': '2026-10-11T12:00:00Z',
    'evidence': [],
    'challenges': [],
    'status': 'committee_assigned',
  };
}

void main() {
  test(
    'demo duplicate retry opens an owned case without hiding changed reports',
    () async {
      final store = MemorySecretStore();
      final prover = OfflineProver(IdentityKey(store));
      final api = RetryApi(await prover.commitment());
      final repo = LiveRepository(
        api,
        ReporterZk(api, prover),
        CaseVault(store),
      );
      final date = DateTime(2026, 10, 11);
      final first = await repo.submit(
        'Bullying',
        'Fictional retry',
        'A fictional workplace scenario.',
        date,
        [],
      );
      final retry = repo.submit(
        'Bullying',
        'Fictional retry',
        'A fictional workplace scenario.',
        date,
        [],
      );
      if (!demoAllowMultipleReports ||
          const String.fromEnvironment('ZK_PROVER') != 'offline') {
        await expectLater(retry, throwsA(isA<ApiFailure>()));
        return;
      }
      final retried = await retry;
      expect(retried.id, first.id);
      expect(retried.alreadySubmitted, isTrue);
      await expectLater(
        repo.submit(
          'Bullying',
          'Changed title',
          'A fictional workplace scenario.',
          date,
          [],
        ),
        throwsA(isA<ApiFailure>()),
      );
      final unowned = LiveRepository(
        api,
        ReporterZk(api, prover),
        CaseVault(MemorySecretStore()),
      );
      await expectLater(
        unowned.submit(
          'Bullying',
          'Fictional retry',
          'A fictional workplace scenario.',
          date,
          [],
        ),
        throwsA(isA<ApiFailure>()),
      );
    },
  );
}
