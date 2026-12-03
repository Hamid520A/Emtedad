// frontend-user/app/layout.tsx
import localFont from 'next/font/local';
import { ThemeProvider } from './providers';
import './globals.css';

const vazirmatn = localFont({
  src: [
    {
      path: './fonts/Vazirmatn-Medium.ttf',
      weight: '100 500',
      style: 'normal',
    },
    {
      path: './fonts/Vazirmatn-Bold.ttf',
      weight: '600 900',
      style: 'normal',
    },
  ],
  variable: '--font-noto-sans-arabic',
  display: 'swap',
});

export const metadata = {
  title: 'اپلیکیشن مسابقات',
  description: 'سیستم برگزاری آزمون و مسابقات',
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="fa" dir="rtl" suppressHydrationWarning className={vazirmatn.variable}>
      <head>
        {/* اسکریپت مینی‌اپ ایتا و تلگرام جهت پشتیبانی از باز کردن لینک‌ها و فایل‌ها در مرورگر نیتیو گوشی */}
        <script src="https://telegram.org/js/telegram-web-app.js" async></script>
        {/* 🌟 سنگر امنیتی بومی و ۱۰۰٪ سازگار با جاوااسکریپت بدون وابستگی به نکست‌جی‌اس */}
        <script
          dangerouslySetInnerHTML={{
            __html: `
              window.Eitaa = window.Eitaa || {};
              window.Eitaa.WebView = window.Eitaa.WebView || {};
              window.Eitaa.WebView.receiveEvent = window.Eitaa.WebView.receiveEvent || function(event, data) {
              };
              document.addEventListener('DOMContentLoaded', function() {
                try {
                  if (window.Telegram && window.Telegram.WebApp) {
                    window.Telegram.WebApp.ready();
                    window.Telegram.WebApp.expand();
                  }
                  if (window.Eitaa && window.Eitaa.WebApp) {
                    window.Eitaa.WebApp.ready();
                    window.Eitaa.WebApp.expand();
                  }
                } catch (e) {
                  console.warn('WebApp init error:', e);
                }
              });
            `,
          }}
        />
      </head>
      <body className={`${vazirmatn.className} font-sans antialiased`}>
        <ThemeProvider>
          {children}
        </ThemeProvider>
      </body>
    </html>
  );
}