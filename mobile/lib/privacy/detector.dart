import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';
import 'package:crypto/crypto.dart';

class PrivacyScan {
  PrivacyScan(this.source) {
    for (final rule in _rules.entries) {
      for (final m in rule.value.allMatches(source)) {
        labels.add(rule.key);
        _hits.add((m.start, m.end));
      }
    }
    _hits.sort((a, b) => a.$1.compareTo(b.$1));
  }
  final String source;
  final labels = <String>{};
  final _hits = <(int, int)>[];

  Iterable<(int, int)> get ranges sync* {
    int start = -1, end = 0;
    for (final (a, b) in _hits) {
      if (start < 0 || a > end) {
        if (start >= 0) yield (start, end);
        start = a;
      }
      if (b > end) end = b;
    }
    if (start >= 0) yield (start, end);
  }

  String get redacted {
    final out = StringBuffer();
    var offset = 0;
    for (final (start, end) in ranges) {
      out
        ..write(source.substring(offset, start))
        ..write('[redacted]');
      offset = end;
    }
    return (out..write(source.substring(offset))).toString();
  }

  static RegExp _match(String pattern) =>
      RegExp(pattern, caseSensitive: false, unicode: true);
  static final _rules = {
    'Email': _match(r'[\w.%+-]{1,64}@[\w.-]{1,190}\.[a-z]{2,24}'),
    'Phone or personal number': _match(
      r'(?<!\w)\+?(?:\d[ ().-]{0,3}){8,15}\d(?!\w)',
    ),
    'Employee or student ID': _match(
      r'\b(?:employee|staff|student|badge|roll|emp|uid|id|aadhaar|passport) *(?:id|no\.?|number)?[ :#-]{0,5}(?=[a-z0-9/-]{0,16}\d)[a-z0-9/-]{3,24}\b',
    ),
    'Personal ID': _match(r'\b(?:[a-z]{5}\d{4}[a-z]|\d{3}-\d{2}-\d{4})\b'),
    'Account or link': _match(r'(?:https?://|www\.)\S+|(?<!\w)@[\w.-]{2,}'),
    'Possible name': RegExp(
      r"\b(?:[Mm]y name is |[Cc]all me |[Tt]his is |[Ii] am |I'm |Mr\.? |Ms\.? |Dr\.? )\p{Lu}[\p{L}'-]+(?: +\p{Lu}[\p{L}'-]+){0,2}",
      unicode: true,
    ),
    'Possible full name': RegExp(
      r"\b\p{Lu}\p{Ll}{1,30} +\p{Lu}[\p{Ll}'-]{1,30}\b",
      unicode: true,
    ),
    'Unique role or small group': _match(
      r"\b(?:the only|only one of|one of (?:two|three|four|five|[2-5])|sole|youngest|oldest|first female|last remaining)\b[^.!?;\n]{0,65}",
    ),
    'Workplace or location': _match(
      r"\b(?:i (?:work|live|sit|study) (?:at|in|on)|i report to|my (?:team|department|manager|address|office) is|my shift|desk|room|cubicle|floor|branch|ward)\s+[^.!?;\n]{1,55}",
    ),
    'Street address': _match(
      r'\b\d{1,5}\s+(?:[\w.-]+ +){1,5}(?:road|rd|street|st|lane|avenue|nagar|block)\b',
    ),
    'Coordinates': _match(r'-?\d{1,3}\.\d{3,}\s*[,;]\s*-?\d{1,3}\.\d{3,}'),
    'Exact time or date': _match(
      r'\b(?:\d{1,2}:\d{2}(?: *[ap]m)?|\d{1,4}[-/]\d{1,2}[-/]\d{1,4}|(?:night|morning|evening) shift)\b',
    ),
  };
}

String neutralName(String name, int index) {
  final ext = name.split('.').last.toLowerCase();
  if (!{'jpg', 'jpeg', 'png', 'pdf', 'txt'}.contains(ext)) {
    throw const FormatException();
  }
  return 'attachment-${index + 1}.$ext';
}

String evidenceDigest(Uint8List bytes) => sha256.convert(bytes).toString();

Future<bool> matchesReview(File file, String? digest) async {
  if (digest == null) return false;
  try {
    final length = await file.length();
    if (length == 0 || length > 20 * 1024 * 1024) return false;
    return (await sha256.bind(file.openRead()).single).toString() == digest;
  } on FileSystemException {
    return false;
  }
}

// Keep only a short local excerpt. Never replace the original bytes with OCR output.
Set<String> inspectText(String text, {bool ocr = false}) {
  final scan = PrivacyScan(text);
  if (scan.labels.isEmpty) return <String>{};
  final clean = PrivacyScan(scan.redacted);
  final masked = clean.redacted;
  final start = (masked.indexOf('[redacted]') - 55).clamp(0, masked.length);
  final end = (start + 160).clamp(0, masked.length);
  return {
    for (final label in scan.labels) ocr ? 'OCR: $label' : label,
    for (final label in clean.labels) 'Check again: $label',
    'Suggested excerpt only (file unchanged)\n${masked.substring(start, end)}',
  };
}

// TIFF IFD0 offsets are relative to the EXIF header.
bool _gps(ByteData data, int base) {
  if (base < 0 || base + 8 > data.lengthInBytes) return false;
  final order = data.getUint16(base) == 0x4949 ? Endian.little : Endian.big;
  if (data.getUint16(base + 2, order) != 42) return false;
  final table = base + data.getUint32(base + 4, order);
  if (table + 2 > data.lengthInBytes) return false;
  final count = data.getUint16(table, order);
  for (int i = 0; i < count; i++) {
    final pos = table + 2 + 12 * i;
    if (pos + 12 > data.lengthInBytes) break;
    if (data.getUint16(pos, order) == 0x8825) return true;
  }
  return false;
}

Set<String> inspectContent(Uint8List bytes, String mime) {
  if (mime == 'text/plain') {
    if (bytes.length > 256 * 1024) {
      return {'Large text file cannot be fully scanned'};
    }
    return inspectText(utf8.decode(bytes));
  }
  final raw = latin1.decode(bytes);
  final flags = <String>{};
  if (mime == 'application/docx') {
    return {
      if (raw.contains('docProps/'))
        'Office document properties may include author and last editor',
      'DOCX cannot be verified or encrypted by this vault. Remove it or export a cleaned PDF.',
    };
  }
  if (mime == 'application/pdf') {
    if (!raw.contains('%%EOF') || raw.contains('/Encrypt')) {
      flags.add('Unreadable or protected PDF');
    }
    if (RegExp(
      r'/(Author|Creator|Producer|Title|Subject|Keywords|ModDate|CreationDate|Metadata)\b',
    ).hasMatch(raw)) {
      flags.add('PDF author, editing or document properties');
    }
    flags.add('Partial scan: first three PDF pages and visible metadata only');
  } else {
    final jpeg = raw.indexOf('Exif\x00\x00');
    final png = raw.indexOf('eXIf');
    if (jpeg >= 0 || png >= 0) {
      flags.add('EXIF camera or capture metadata');
      if (_gps(ByteData.sublistView(bytes), jpeg >= 0 ? jpeg + 6 : png + 4)) {
        flags.add('GPS location');
      }
    }
    if (RegExp('tEXt|iTXt|zTXt|Photoshop|IPTC').hasMatch(raw)) {
      flags.add('Image comments or editor metadata');
    }
    flags.add('Check faces, badges and background details');
  }
  if (RegExp('GPSLatitude|GPSLongitude|GPSPosition|exif:GPS').hasMatch(raw)) {
    flags.add('GPS location');
  }
  if (RegExp('xmpmeta|dc:creator|dc:title|xpacket').hasMatch(raw)) {
    flags.add('XMP document metadata');
  }
  return flags;
}
