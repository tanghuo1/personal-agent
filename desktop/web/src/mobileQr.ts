// R16 手机端配对二维码：用 qrcode 的 create() 取模块矩阵后自拼 SVG path，
// 不依赖 canvas（jsdom / 桌面前端都能直接渲染）。

import QRCode from "qrcode";

export interface QrSvgModel {
  /** 含静区的总边长（模块数）。 */
  size: number;
  viewBox: string;
  /** 所有黑色模块合并成的一条 path。 */
  path: string;
}

export function buildQrSvgModel(text: string, quietZone = 4): QrSvgModel {
  const qr = QRCode.create(text, { errorCorrectionLevel: "M" });
  const modules = qr.modules;
  const count = modules.size;
  const total = count + quietZone * 2;
  let path = "";
  for (let row = 0; row < count; row++) {
    let col = 0;
    while (col < count) {
      if (!modules.get(row, col)) {
        col++;
        continue;
      }
      let run = 1;
      while (col + run < count && modules.get(row, col + run)) run++;
      path += `M${col + quietZone},${row + quietZone}h${run}v1h-${run}z`;
      col += run;
    }
  }
  return { size: total, viewBox: `0 0 ${total} ${total}`, path };
}
