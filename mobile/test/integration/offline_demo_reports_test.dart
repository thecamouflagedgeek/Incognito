import 'package:flutter_test/flutter_test.dart';
import 'package:mobile/integration/secret_store.dart';
import 'package:mobile/integration/zk_prover.dart';

void main() {
  test(
    'offline demo permits fresh reports while preserving normal replay scope',
    () async {
      final prover = OfflineProver(IdentityKey(MemorySecretStore()));
      final identity = await prover.commitment();
      Future<Map<String, dynamic>> proof({bool demo = false}) => prover.prove(
        members: [identity],
        onchainRoot: '1',
        message: 'm:fictional',
        scope: 'complaint:2026-10-11',
        demoReportNonce: demo,
      );
      final normal = await proof();
      expect((await proof())['nullifier'], normal['nullifier']);
      final first = await proof(demo: true);
      final second = await proof(demo: true);
      expect(first['nullifier'], isNot(second['nullifier']));
      expect(first['scope'], normal['scope']);
      expect(first['message'], normal['message']);
      expect(await prover.commitment(), identity);
    },
  );
}
