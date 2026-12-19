'use strict';
// isSecurityText decides which spreading stories get an exposure check (oci/tg/alert/alertd.js securitySpread):
// software vulnerabilities and crypto incidents (owner 2026-11-09).
const assert = require('assert'), path = require('path'), fs = require('fs');
const src = fs.readFileSync(path.join(__dirname, '../oci/tg/alert/ledger.js'), 'utf8');
const start = src.indexOf('const SECURITY_RE'), end = src.indexOf('module.exports = {isSecurityText');
const {isSecurityText, cvesOf} = new Function(src.slice(start, end) + 'return {isSecurityText, cvesOf};')();

for (const t of ['리눅스 커널 취약점 CVE-2026-98432 확인하세요', 'Chrome zero-day exploited in the wild', 'Critical RCE in OpenSSH',
  '원격 코드 실행 가능', 'npm 공급망 공격 주의', 'malicious npm package steals keys', '악성 패키지 발견'])
  assert.ok(isSecurityText(t), t);
for (const t of ['Binance hack: withdrawals reopened', 'DeFi protocol exploit drains $5M',
  'Keplr Wallet reports unauthorized transactions on Google/Apple login accounts', '코스모스 지갑 케플러, 구글 로그인 계정 일부서 비정상 거래 발생',
  '바이낸스 해킹 사건 정리', 'Blockdaemon validator private keys compromised, Solana staking customers notified', '거래소 핫월렛 자산 탈취'])
  assert.ok(isSecurityText(t), t);
for (const t of ['$BTC 신고가', '', null, 'PRCE token listing', 'Growth hack ideas for startups', 'Hacker News front page today',
  '바이낸스 신규 상장 안내', 'Keplr wallet adds new chain support', '개인정보 유출 사고 공지', '비트코인 현물 ETF 4억 달러 순유출'])
  assert.ok(!isSecurityText(t), String(t));
assert.deepStrictEqual(cvesOf('cve-2026-98432 and CVE-2026-98432, CVE-2025-1234'), ['CVE-2026-98432', 'CVE-2025-1234']);
assert.deepStrictEqual(cvesOf('none'), []);
console.log('security-spread ok');
