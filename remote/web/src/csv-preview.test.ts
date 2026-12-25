import assert from "node:assert/strict";
import test from "node:test";
import { parseCsvPreview } from "./csv-preview.js";

test("CSVのBOM、引用符、改行、空欄を表のデータとして保持する", () => {
  assert.deepEqual(parseCsvPreview('\uFEFF名前,備考,空欄\r\n太郎,"A, B\n""引用""",\r\n'), {
    rows: [["名前", "備考", "空欄"], ["太郎", 'A, B\n"引用"', ""]], columns: 3, truncated: false,
  });
  assert.deepEqual(parseCsvPreview(""), { rows: [], columns: 0, truncated: false });
  assert.deepEqual(parseCsvPreview("a,\r\n\r\nb").rows, [["a", ""], ["b"]]);
});

test("CSVプレビューは指定した行列数に制限し、壊れた引用符を表示しない", () => {
  assert.deepEqual(parseCsvPreview("a,b,c\n1,2,3", 1, 2), {
    rows: [["a", "b"]], columns: 2, truncated: true,
  });
  assert.throws(() => parseCsvPreview('"未完了'), /引用符/);
});
