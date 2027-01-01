# التدقيق العدائي الثاني (Fresh-Eyes) — Batch 01–04

مراجعة مستقلة بعين جديدة دون ثقة بالتدقيق السابق، وإصلاح جذري لأخطر العيوب الحقيقية.

## أخطر ما وُجد وأُصلح
- **Batch 01:** الـWorkflow كان يبني sidecar تجريبي بلا Control Plane API — صار يبني `app/backend_main.py`/`app/runner_main.py` الحقيقيين مع runtime hook. مهلة HTTP كلية في Rust ضد slow-drip، إصلاح فيض chunked، allowlist صارمة لمسارات الـproxy، ACL أقل صلاحية في AppContainer مع رفض reparse، وسياسة أسماء أسرار أوسع (bearer/session/totp/recovery/pwd). CI صار يشغّل اختبارات Rust الوحدوية بعدّ دقيق.
- **Batch 02:** الموافقة مربوطة بلقطة حالة/نسخة الهدف (migration 0006) فلا تُبعث موافقة قديمة، منع ازدواج الموافقات المعلّقة، مهام المشروع المؤرشف محمية بشرط داخل UPDATE، ورفض JSON بمفاتيح مكررة وأسماء bidi.
- **Batch 03:** سباق cancel×claim مثبّت بالحالة والمحاولة مع إعادة قيادة، منع spawn بعد إلغاء، recovery لعمل ممكن الحي أو ملغي النية يذهب `unknown` لا retry حر، مهلة timeout ملزمة عند publish، heartbeat يعيد المحاولة، إعادة فحص الموافقة عند كل claim/retry، ومنع إنشاء runner عند فشل claim.
- **Batch 04:** سد ثغرات تنقيح/تصنيف الأسرار (aws_secret/AccountKey/key=/بطاقات/SSN/Authorization Token)، الإنفاق الخارجي للمالك فقط مع سقف تزامن، ربط مفتاح المزود بأصله ومنع Bearer بنص واضح، usage ناقص = تكلفة مجهولة لا صفر، إصلاح انكسار موافقة artifact الطويل وجمود الموافقات المنتهية/المرفوضة، وrecover للعالق فقط مع حفظ المحاسبة.

## التحقق
- `pytest tests`: **185 ناجحة**. Ruff check/format نظيفان في الجذر وvalidation.
- Batch 01 unit: 167، integration: 4 (من إصلاحات المنطقة)، cargo check/clippy لهدف Windows ناجحان محلياً.

## غير مثبت بصدق
Windows/AppContainer/NSIS/WebView2 حياً بانتظار CI، المزودات الحية غير مجرّبة، وبعض ملاحظات Low/Medium التوثيقية والتشغيلية مؤجلة عمداً لعدم كونها عيوباً حقيقية عاجلة.

الحكم: **READY TO PUSH لمراجعة المالك** — لا دفع ولا دمج ولا CI في هذه المراجعة.
