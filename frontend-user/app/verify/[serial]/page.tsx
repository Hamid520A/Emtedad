'use client';

import { useEffect, useState } from 'react';
import { useParams, useSearchParams } from 'next/navigation';

type VerifyResult = {
  valid: boolean;
  status: 'active' | 'revoked';
  message?: string;
  serial_number: string;
  holder_name?: string;
  national_id_masked?: string;
  contest_title?: string;
  certificate_title?: string;
  rank?: string;
  issued_at?: string;
};

const toFaDigits = (v: string) => v.replace(/\d/g, (d) => '۰۱۲۳۴۵۶۷۸۹'[Number(d)]);

export default function VerifyCertificatePage() {
  const params = useParams<{ serial: string }>();
  const searchParams = useSearchParams();
  const serial = params?.serial || '';
  const code = searchParams.get('k') || '';

  const [loading, setLoading] = useState(true);
  const [data, setData] = useState<VerifyResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!serial || !code) {
      setError('لینک استعلام ناقص یا نامعتبر است.');
      setLoading(false);
      return;
    }

    const baseUrl = (process.env.NEXT_PUBLIC_API_URL || '/api').replace(/\/$/, '');
    fetch(`${baseUrl}/certificates/verify/${encodeURIComponent(serial)}?k=${encodeURIComponent(code)}`)
      .then(async (res) => {
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
          throw new Error(body.detail || 'گواهی معتبری با این مشخصات یافت نشد.');
        }
        setData(body);
      })
      .catch((err) => setError(err.message || 'خطا در برقراری ارتباط با سرور.'))
      .finally(() => setLoading(false));
  }, [serial, code]);

  return (
    <main className="min-h-screen bg-[#FAF7F0] flex items-center justify-center p-4">
      <div className="w-full max-w-md rounded-2xl bg-white shadow-lg border border-[#E5D9BD] p-6 text-right">
        <h1 className="text-lg font-bold text-[#0D4454] text-center pb-4 border-b border-gray-100">
          استعلام اصالت گواهی‌نامه امتداد امام
        </h1>

        {loading && (
          <p className="py-10 text-center text-sm text-gray-500">در حال بررسی اصالت گواهی...</p>
        )}

        {!loading && error && (
          <div className="mt-5 rounded-xl bg-red-50 border border-red-200 p-4 text-center">
            <p className="font-bold text-red-700">گواهی نامعتبر است</p>
            <p className="mt-1 text-sm text-red-600">{error}</p>
          </div>
        )}

        {!loading && data && !data.valid && (
          <div className="mt-5 rounded-xl bg-amber-50 border border-amber-200 p-4 text-center">
            <p className="font-bold text-amber-800">{data.message || 'این گواهی باطل شده است.'}</p>
            <p className="mt-2 text-xs text-gray-600">
              شماره سریال: {toFaDigits(data.serial_number)}
            </p>
          </div>
        )}

        {!loading && data && data.valid && (
          <div className="mt-5 space-y-4">
            <div className="rounded-xl bg-emerald-50 border border-emerald-200 p-3 text-center">
              <p className="font-bold text-emerald-800">✓ این گواهی‌نامه معتبر و مورد تأیید است</p>
            </div>

            <dl className="divide-y divide-gray-100 text-sm">
              <div className="py-2.5 flex justify-between gap-2">
                <dt className="text-gray-500">دارنده گواهی</dt>
                <dd className="font-bold text-gray-900">{data.holder_name}</dd>
              </div>
              <div className="py-2.5 flex justify-between gap-2">
                <dt className="text-gray-500">کد ملی</dt>
                <dd className="font-medium text-gray-800" dir="ltr">
                  {toFaDigits(data.national_id_masked || '---')}
                </dd>
              </div>
              <div className="py-2.5 flex justify-between gap-2">
                <dt className="text-gray-500">دوره / مسابقه</dt>
                <dd className="font-medium text-gray-900">{data.contest_title}</dd>
              </div>
              <div className="py-2.5 flex justify-between gap-2">
                <dt className="text-gray-500">رتبه کسب‌شده</dt>
                <dd className="font-bold text-[#0D4454]">{data.rank}</dd>
              </div>
              <div className="py-2.5 flex justify-between gap-2">
                <dt className="text-gray-500">تاریخ صدور</dt>
                <dd className="font-medium text-gray-800">{toFaDigits(data.issued_at || '---')}</dd>
              </div>
              <div className="py-2.5 flex justify-between gap-2">
                <dt className="text-gray-500">شماره سریال</dt>
                <dd className="font-medium text-gray-800">{toFaDigits(data.serial_number)}</dd>
              </div>
            </dl>
          </div>
        )}
      </div>
    </main>
  );
}