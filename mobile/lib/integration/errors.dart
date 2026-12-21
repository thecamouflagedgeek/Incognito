import 'api_client.dart';
import 'reporter_zk.dart';
import 'zk_prover.dart';
import 'webview_prover.dart';

/// User-facing text for integration failures. Never includes server internals or identifiers.
String friendlyError(
  Object error, {
  String fallback = 'Something went wrong. Please try again.',
}) {
  if (error is NotEnrolled) {
    return 'This phone is not verified yet. Verify your membership first.';
  }
  if (error is GroupRootMismatch) {
    return 'The member list changed while preparing your proof. Please try again.';
  }
  if (error is ProverFailure) {
    return 'Could not prepare your membership proof on this phone. Check your connection and try again.';
  }
  if (error is ApiFailure) {
    if (error.reason == 'claim_integrity') {
      if (error.flags.contains('duplicate_content')) {
        return 'This exact report is already submitted. Check My Reports for your existing case.';
      }
      if (error.flags.contains('too_little_detail')) {
        return 'Please describe the situation in at least 10 characters. Your draft is saved here.';
      }
      return 'Please check the report title and description. Your draft remains here.';
    }
    return switch (error.reason) {
      'evidence_changed' => 'A file changed or disappeared. Upload stopped. Check My Reports before retrying.',
      'replay' => 'This proof was already used. Check My Reports before retrying.',
      'mode_mismatch' => 'This server does not match the configured verification mode.',
      'proof_expired' => 'Your proof expired. Retry to prepare a fresh proof.',
      'verification_unavailable' => 'Membership verification could not be confirmed.',
      'bad_enroll_code' =>
        'This one-time code is invalid, expired or already used. Contact HR.',
      'network_error' =>
        'No connection to INCOGNITO. Check your network and retry.',
      'case_not_found' => 'This case is not available on this phone.',
      'missing_witness_code' => 'Enter your witness code first.',
      'invitation_not_found' => 'That witness code has no invitations.',
      'already_responded' => 'You have already responded to this invitation.',
      'unknown_category' => 'Please select a supported report category.',
      'invalid_payload' =>
        'Please check the required report fields. Your draft remains here.',
      'too_many_files' => 'A case can hold up to five evidence files.',
      'file_too_large' => 'Each evidence file must be under 20 MB.',
      'invalid_proof' ||
      'unknown_root' ||
      'root_expired' => 'Your membership proof was not accepted. Please retry.',
      _ => fallback,
    };
  }
  return fallback;
}
