import 'dart:io';
import 'dart:isolate';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../integration/live_repository.dart' show detectEvidenceMime;
import 'detector.dart';

typedef SelectedFile = ({String name, String? path});
typedef Review = ({String title, String text, Map<String, String> hashes});

Future<({String mime, String hash, Set<String> issues})> _inspect(
  String path,
  String name,
) => Isolate.run(() async {
  final file = File(path);
  final size = await file.length();
  if (size < 1 || size > 20 * 1024 * 1024) throw const FormatException();
  final bytes = await file.readAsBytes();
  final mime = name.toLowerCase().endsWith('.docx')
      ? 'application/docx'
      : detectEvidenceMime(bytes, name);
  return (
    mime: mime,
    hash: evidenceDigest(bytes),
    issues: inspectContent(bytes, mime),
  );
});

Widget _highlight(PrivacyScan scan) {
  final spans = <TextSpan>[];
  var pos = 0;
  for (final (start, end) in scan.ranges) {
    spans.add(TextSpan(text: scan.source.substring(pos, start)));
    spans.add(
      TextSpan(
        text: scan.source.substring(start, end),
        style: const TextStyle(
          backgroundColor: Color(0xffffe2ad),
          color: Color(0xff583300),
        ),
      ),
    );
    pos = end;
  }
  spans.add(TextSpan(text: scan.source.substring(pos)));
  return Text.rich(TextSpan(children: spans));
}

Future<Review?> reviewPrivacy(
  BuildContext context, {
  String title = '',
  required String text,
  required List<SelectedFile> files,
  required bool demo,
}) async {
  final scans = [PrivacyScan(title), PrivacyScan(text)];
  final risks = {for (final scan in scans) ...scan.labels};
  if (files.isEmpty && risks.isEmpty) {
    return (title: title, text: text, hashes: <String, String>{});
  }
  final hashes = <String, String>{};
  final warnings = <String>[];
  var blocked = false;
  for (final (index, file) in files.indexed) {
    if (!context.mounted) return null;
    final path = file.path;
    final clues = PrivacyScan(file.name.replaceAll('_', ' ')).labels;
    final label = 'File ${index + 1}';
    try {
      if (path == null) throw const FormatException();
      final result = await _inspect(path, file.name);
      if (result.mime == 'application/docx') {
        blocked = true;
        warnings.add('$label · ${result.issues.join('. ')}');
        continue;
      }
      final alias = neutralName(file.name, index);
      hashes[path] = result.hash;
      warnings.add(
        '$label · Filename replaced with $alias${clues.isEmpty ? '' : ' (${clues.join(', ')})'}',
      );
      final issues = result.issues;
      if (result.mime != 'text/plain') {
        try {
          final recognized = await const MethodChannel('incognito/privacy')
              .invokeMethod<String>('ocr', {
                'path': path,
                'pdf': result.mime == 'application/pdf',
              })
              .timeout(const Duration(seconds: 50));
          if (recognized == null || recognized.trim().isEmpty) {
            issues.add('Unreadable or no OCR text. Check manually');
          } else {
            issues.addAll(PrivacyScan(recognized).labels.map((v) => 'OCR: $v'));
          }
        } catch (_) {
          issues.add('OCR unavailable. Check manually');
        }
      }
      if (issues.isNotEmpty) warnings.add('Unresolved · ${issues.join(' · ')}');
    } catch (_) {
      blocked = true;
      warnings.add(
        '$label · Unreadable or unsupported. Remove it or select a readable JPEG, PNG, PDF or text file.',
      );
    }
  }
  if (!context.mounted) return null;
  final preview = scans.map((s) => PrivacyScan(s.redacted)).toList();
  final remaining = {for (final scan in preview) ...scan.labels};
  var redact = risks.isNotEmpty;
  var accepted = false;
  return showDialog<Review>(
    context: context,
    barrierDismissible: false,
    builder: (dialog) => StatefulBuilder(
      builder: (context, update) {
        final chosen = redact ? preview : scans;
        final unresolved = redact ? remaining : risks;
        final needsConsent = unresolved.isNotEmpty || files.isNotEmpty;
        final tooLong =
            chosen.first.source.length > 120 ||
            chosen.last.source.length > (title.isEmpty ? 20000 : 10000);
        return AlertDialog(
          title: const Text('Privacy review'),
          scrollable: true,
          content: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              const Text(
                'Checked on this device. Automated checks can miss identifying details.',
              ),
              if (risks.isNotEmpty) ...[
                const SizedBox(height: 12),
                Text(
                  risks.join(' · '),
                  style: const TextStyle(fontWeight: FontWeight.bold),
                ),
                for (final scan in scans)
                  if (scan.labels.isNotEmpty) _highlight(scan),
                const Text(
                  'Replace names with roles and generalize exact places or times.',
                ),
                SwitchListTile(
                  contentPadding: EdgeInsets.zero,
                  title: const Text('Use suggested redactions'),
                  value: redact,
                  onChanged: (v) => update(() {
                    redact = v;
                    accepted = false;
                  }),
                ),
                Text(
                  redact
                      ? 'Redacted preview · re-scanned'
                      : 'Original text to send',
                  style: const TextStyle(fontWeight: FontWeight.bold),
                ),
                for (final scan in chosen)
                  if (scan.source.isNotEmpty) _highlight(scan),
                if (unresolved.isNotEmpty)
                  Text('Unresolved: ${unresolved.join(', ')}'),
                if (tooLong)
                  const Text('Edit the text to fit the report length limit.'),
              ],
              for (final warning in warnings)
                Padding(
                  padding: const EdgeInsets.only(top: 10),
                  child: Text(warning),
                ),
              if (files.isNotEmpty)
                Text(
                  demo
                      ? 'Demo only. Files stay on this device.'
                      : 'Original files are encrypted unchanged. Investigators can see embedded metadata and visible text after decryption. Remove risky files or select a cleaned copy.',
                ),
              if (needsConsent && !blocked)
                CheckboxListTile(
                  contentPadding: EdgeInsets.zero,
                  title: const Text(
                    'I reviewed the remaining risks and want to proceed.',
                  ),
                  value: accepted,
                  onChanged: (v) => update(() => accepted = v == true),
                ),
            ],
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(dialog),
              child: const Text('Go back and edit'),
            ),
            FilledButton(
              onPressed: blocked || tooLong || (needsConsent && !accepted)
                  ? null
                  : () {
                      Navigator.pop(dialog, (
                        title: chosen.first.source,
                        text: chosen.last.source,
                        hashes: hashes,
                      ));
                    },
              child: Text(demo ? 'Confirm demo' : 'Submit reviewed report'),
            ),
          ],
        );
      },
    ),
  );
}
