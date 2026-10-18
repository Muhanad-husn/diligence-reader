// The endnotes of a levels report: report.md marks each sentence with numbers, [3] or [3, 4],
// and its last "## Notes" section lists each number as "3. A01 doc.txt, lines 3, 7", the
// document and the lines its cited sections start at. parse reads that section into each
// number's document and the anchor of its first line, doc#l3, which sections.jsonl carries.
// link swaps every marker in the body for the text a function gives each number, and leaves
// the Notes section as it is. Plain script, no build step; app.js reads it as DiligenceEndnotes.
"use strict";

var DiligenceEndnotes = (function () {
  const HEADING = /^## Notes[ \t]*$/m;
  const NOTE = /^(\d+)\. (A\d+) (.+?)(?:, lines (.+))?$/;
  const MARKER = /\[(\d+(?:,\s*\d+)*)\]/g;

  // The report split at its Notes heading: the body, and the Notes section with its heading.
  function split(text) {
    const found = HEADING.exec(text);
    if (!found) return [text, ""];
    return [text.slice(0, found.index), text.slice(found.index)];
  }

  // Each number of the Notes section as its document and the anchor of its first line.
  function parse(text) {
    const notes = {};
    for (const line of split(text)[1].split(/\r?\n/)) {
      const found = NOTE.exec(line.trim());
      if (!found) continue;
      const doc = found[3];
      const first = (found[4] || "").split(",")[0].trim();
      notes[found[1]] = { doc, anchor: first ? doc + "#l" + first : "" };
    }
    return notes;
  }

  // The report with each marker number the Notes section names given by make(number, note).
  function link(text, make) {
    const notes = parse(text);
    const [body, rest] = split(text);
    const linked = body.replace(MARKER, (whole, numbers) => {
      const parts = numbers.split(/,\s*/);
      if (!parts.every((number) => notes[number] && notes[number].anchor)) return whole;
      return "[" + parts.map((number) => make(number, notes[number])).join(", ") + "]";
    });
    return linked + rest;
  }

  return { parse, link };
})();
