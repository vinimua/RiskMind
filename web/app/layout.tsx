import type { ReactNode } from "react";
import "./globals.css";

export const metadata = {
  title: "RiskMind | 信贷模型风控",
  description: "信贷模型异常监测与风险分析工作台",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
