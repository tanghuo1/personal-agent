// electron-builder 配置：以 package.json 的 build 段为基线，按环境变量决定是否签名。
//
// 用法（desktop/app/ 目录内，或由 scripts/build_desktop.py 调用）：
//   electron-builder --win nsis portable -c electron-builder.config.cjs
//
// 签名策略（无密钥时必须仍能构建）：
//  - CSC_LINK / WIN_CSC_LINK（.pfx 路径或 base64）存在 → signtool 签名，
//    密码取 CSC_KEY_PASSWORD / WIN_CSC_KEY_PASSWORD（缺失时给警告）。
//  - 否则若 Azure Trusted Signing 三件套齐全 → 用 azureSignOptions。
//  - 都没有 → 不签名，保持 signAndEditExecutable: false（沿用基线行为）。
//
// Azure 变量名（PA_ 前缀优先，便于本地覆盖）：
//   PA_AZURE_ENDPOINT / AZURE_CODE_SIGNING_ENDPOINT
//   PA_AZURE_CERTIFICATE_PROFILE / AZURE_CERTIFICATE_PROFILE_NAME
//   PA_AZURE_CODE_SIGNING_ACCOUNT / AZURE_CODE_SIGNING_ACCOUNT_NAME
// 认证沿用 Azure Identity 环境变量（AZURE_TENANT_ID / AZURE_CLIENT_ID /
// AZURE_CLIENT_SECRET 等），electron-builder 自己读取。

"use strict";

const pkg = require("./package.json");

const BASE = pkg.build || {};

const env = (...names) => {
  for (const name of names) {
    const value = (process.env[name] || "").trim();
    if (value) return value;
  }
  return "";
};

const pfx = env("CSC_LINK", "WIN_CSC_LINK");
const pfxPassword = env("CSC_KEY_PASSWORD", "WIN_CSC_KEY_PASSWORD");

const azure = {
  endpoint: env("PA_AZURE_ENDPOINT", "AZURE_CODE_SIGNING_ENDPOINT"),
  certificateProfileName: env(
    "PA_AZURE_CERTIFICATE_PROFILE",
    "AZURE_CERTIFICATE_PROFILE_NAME",
  ),
  codeSigningAccountName: env(
    "PA_AZURE_CODE_SIGNING_ACCOUNT",
    "AZURE_CODE_SIGNING_ACCOUNT_NAME",
  ),
};
const azureGiven = Object.values(azure).some(Boolean);
const azureComplete = Object.values(azure).every(Boolean);
const azureIdentity =
  env("AZURE_TENANT_ID") && env("AZURE_CLIENT_ID") && (env("AZURE_CLIENT_SECRET") || env("AZURE_CLIENT_CERTIFICATE_PATH"));

function configureSigning(win) {
  if (pfx) {
    if (!pfxPassword) {
      console.warn(
        "[signing] CSC_LINK 已设置但缺少 CSC_KEY_PASSWORD；若证书有密码，signtool 会失败。",
      );
    }
    console.log("[signing] 启用 signtool 签名（CSC_LINK）。");
    // signtool 从环境变量取证书；必须打开 exe 编辑/签名开关。
    return { ...win, signAndEditExecutable: true };
  }
  if (azureGiven && azureComplete) {
    if (!azureIdentity) {
      console.warn(
        "[signing] Azure Trusted Signing 参数齐全，但缺少 AZURE_TENANT_ID / " +
          "AZURE_CLIENT_ID / 凭据；electron-builder 会在签名阶段报错。",
      );
    }
    console.log(
      "[signing] 启用 Azure Trusted Signing（" +
        `${azure.codeSigningAccountName} / ${azure.certificateProfileName}）。`,
    );
    return {
      ...win,
      signAndEditExecutable: true,
      azureSignOptions: { ...azure },
    };
  }
  if (azureGiven) {
    console.warn(
      "[signing] Azure Trusted Signing 参数不完整（需要 endpoint / " +
        "certificateProfileName / codeSigningAccountName）；本次按未签名构建。",
    );
    return { ...win, signAndEditExecutable: BASE.win?.signAndEditExecutable ?? false };
  }
  console.log("[signing] 未发现签名凭据（CSC_LINK / Azure），构建未签名产物。");
  return { ...win, signAndEditExecutable: BASE.win?.signAndEditExecutable ?? false };
}

module.exports = {
  ...BASE,
  win: configureSigning(BASE.win || {}),
  nsis: {
    ...(BASE.nsis || {}),
    // 安装包名带版本（${version} 由 electron-builder 替换）。
    artifactName: "PersonalAgent-Setup-${version}.${ext}",
  },
  portable: {
    ...(BASE.portable || {}),
    artifactName: "PersonalAgent-Portable-${version}.${ext}",
  },
};