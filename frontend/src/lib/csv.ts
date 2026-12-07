/** A spreadsheet runs a cell starting with one of these as a formula, and transcripts are caller speech. */
const FORMULA = /^\s*[=+\-@＝＋－＠]|^[\t\r\n]/;

function cell(value: string | number | boolean | null | undefined): string {
  let text = String(value ?? '');
  if (typeof value === 'string' && FORMULA.test(text)) text = `'${text}`;
  return `"${text.replaceAll('"', '""')}"`;
}

/** A CSV file. The byte order mark makes Excel read Hindi and Telugu text as UTF-8. */
export function csvFile(rows: (string | number | boolean | null | undefined)[][]): Blob {
  return new Blob(['﻿' + rows.map((row) => row.map(cell).join(',')).join('\r\n') + '\r\n'], { type: 'text/csv;charset=utf-8' });
}
