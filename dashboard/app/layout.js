import "./globals.css";
import Link from "next/link";

export const metadata = { title: "GTM Engine", robots: { index: false, follow: false } };

export default function RootLayout({ children }) {
  return (
    <html lang="en">
      <body>
        <header className="top">
          <Link href="/" className="brand">GTM Engine</Link>
          <nav>
            <Link href="/">Home</Link>
            <Link href="/settings">Settings</Link>
          </nav>
        </header>
        <main>{children}</main>
      </body>
    </html>
  );
}
