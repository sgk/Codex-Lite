export function parseCsvPreview(source: string, maxRows = 200, maxColumns = 40): { rows: string[][]; columns: number; truncated: boolean } {
  source = source.replace(/^\uFEFF/, "");
  const rows: string[][] = [];
  let row: string[] = [];
  let field = "";
  let state: "plain" | "quoted" | "closed" = "plain";
  let columns = 0;
  let truncated = false;
  let rowStarted = false;
  function addField(): void {
    if (row.length < maxColumns) row.push(field);
    else truncated = true;
    field = "";
    state = "plain";
  }
  function addRow(): void {
    addField();
    columns = Math.max(columns, row.length);
    rows.push(row);
    row = [];
    rowStarted = false;
  }
  for (let i = 0; i < source.length; i++) {
    const ch = source[i];
    if (rows.length === maxRows) {
      truncated = true;
      break;
    }
    if (state === "quoted") {
      if (ch !== '"') field += ch;
      else if (source[i + 1] === '"') { field += '"'; i++; }
      else state = "closed";
    } else if (ch === ",") {
      rowStarted = true;
      addField();
    } else if (ch === "\n" || ch === "\r") {
      if (rowStarted) addRow();
      if (ch === "\r" && source[i + 1] === "\n") i++;
    } else if (state === "closed") {
      throw new Error("CSVの引用符の形式が正しくありません。");
    } else if (ch === '"' && field === "") {
      rowStarted = true;
      state = "quoted";
    } else {
      rowStarted = true;
      field += ch;
    }
  }
  if (state === "quoted") throw new Error("CSVの引用符が閉じられていません。");
  if (rowStarted) addRow();
  return { rows, columns, truncated };
}
