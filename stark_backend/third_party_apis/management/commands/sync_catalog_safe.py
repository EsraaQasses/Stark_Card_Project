"""Audit/provider-sync + conservative new product staging.

Without flags: read-only report from cached ExternalProduct records.
--sync-existing calls the existing guarded provider synchronizer and writes its audit logs.
--stage-new creates DISABLED draft Product/StoreProduct pairs for unambiguous matches.
No flag can automatically publish a newly imported product.
"""
import csv
import re
import unicodedata
from collections import Counter
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from store.models import ExternalProduct, Product, Section, StoreProduct
from third_party_apis.models import ThirdPartyAPI
from third_party_apis.services.product_sync_service import ProductSynchronizationService, ProductSyncBusy


def normalized(s):
    s = unicodedata.normalize('NFKC', str(s or '')).casefold()
    s = re.sub(r'[\u064b-\u065f\u0670]', '', s)
    s = s.replace('أ', 'ا').replace('إ', 'ا').replace('آ', 'ا').replace('ة', 'ه').replace('ى', 'ي')
    return ' '.join(re.findall(r'[\w]+', s, flags=re.UNICODE))


def family(s):
    value = normalized(s)
    if any(t in value for t in ('سيريتل', 'سيريا تيل', 'سيرياتيل', 'syriatel')):
        return 'syriatel'
    if re.search(r'(?<!\w)mtn(?!\w)', value) or 'ام تي ان' in value:
        return 'mtn'
    return ''


def service_kind(name):
    """Conservative service identity; unknown is not a match."""
    n = normalized(name)
    if re.search(r'فواتير|فاتوره|\bbills?\b|\bbilling\b', n):
        kind = 'bills'
    elif re.search(r'كاش|\bcash\b', n):
        kind = 'cash'
    elif re.search(r'وحدات|\bunits?\b|\btop up\b|\btopup\b', n):
        kind = 'units'
    elif re.search(r'رصيد|\bbalance\b', n):
        kind = 'balance'
    else:
        return ''
    wholesale = bool(re.search(r'جمله|\bwholesale\b|\bbulk\b', n))
    return kind + (':wholesale' if wholesale else ':retail')


def service_identity(ext):
    """Only match proven carrier/service families, not arbitrary similar names."""
    fam = family(ext.name)
    kind = service_kind(ext.name)
    return (fam, kind) if fam and kind else None


def section_for(ext, sections):
    """Assign only to unambiguous existing *leaf* sections."""
    n = normalized(ext.name)
    category = normalized(ext.category)
    fam = family(ext.name)
    if fam:
        candidates = [s for s in sections if s.father_section_id and
                      family(f'{s.name_ar} {s.name_en}') == fam]
        return candidates[0] if len(candidates) == 1 else None

    # A short, deliberately conservative list; never send PSN USA/UAE to PSN LEB.
    exact_aliases = (
        (38, ('itunes', 'ايتونز', 'ايتونز', 'ايتونز', 'آيتونز')),
        (41, ('dft pro', 'dft pro tool')),
        (42, ('unlocktool', 'unlock tool', 'انلوك تول')),
        (43, ('chimera', 'شيميرا')),
    )
    for section_id, aliases in exact_aliases:
        if any(a in n for a in aliases):
            matches = [s for s in sections if s.id == section_id and s.father_section_id]
            return matches[0] if len(matches) == 1 else None

    if ('free fire' in n or 'فري فاير' in n) and ('id' in n.split() or 'الايدي' in n or 'الايدي' in n):
        matches = [s for s in sections if s.id == 36 and s.father_section_id]
        return matches[0] if len(matches) == 1 else None

    # Exact category-to-leaf matching; a top-level section is not a safe target.
    if category and category != 'general':
        candidates = [s for s in sections if s.father_section_id
                      and category in (normalized(s.name_en), normalized(s.name_ar))]
        return candidates[0] if len(candidates) == 1 else None
    return None


def cross_provider_conflict(ext, alaa_names, alaa_identities, alaa_families):
    """Never automatically stage a Stark service conflicting with Alaeddin.

    Carrier-only labels (e.g. 'Syriatel') and unclear services go to review.
    """
    if normalized(ext.name) in alaa_names:
        return 'POTENTIAL_DUPLICATE_ALAAEDDIN'
    identity = service_identity(ext)
    if identity and identity in alaa_identities:
        return 'POTENTIAL_DUPLICATE_ALAAEDDIN'
    if family(ext.name) in alaa_families:
        # The carrier is covered by Alaeddin but service equivalence is unknown.
        return 'REVIEW_CROSS_PROVIDER_SERVICE'
    return None


def provider_options(ext):
    data = ext.external_data or {}
    options = data.get('quantity_options')
    if options is None and isinstance(data.get('original_data'), dict):
        options = (data['original_data'].get('quantity') or {}).get('options')
    if not isinstance(options, list) or not options:
        return None
    try:
        result = [Decimal(str(v)) for v in options]
        if len(set(result)) != len(result) or not all(x.is_finite() and x > 0 for x in result):
            return None
        return result
    except (InvalidOperation, TypeError, ValueError):
        return None


class Command(BaseCommand):
    help = 'Review Alaeddin/Stark products, sync existing statuses and stage unambiguous NEW products disabled.'

    def add_arguments(self, parser):
        parser.add_argument('--sync-existing', action='store_true', help='Fetch providers and update existing availability/cache.')
        parser.add_argument('--stage-new', action='store_true', help='Stage DISABLED review-only Alaeddin drafts; requires --provider 2.')
        parser.add_argument('--report', type=str, help='Optional CSV report path (avoid public web paths).')
        parser.add_argument('--max-lines', type=int, default=40)
        parser.add_argument('--provider', type=int, choices=[2, 3], help='Optional provider for report/staging only')

    def handle(self, *args, **opts):
        if opts['stage_new'] and opts['sync_existing']:
            raise CommandError('Run catalog synchronization and draft staging separately.')
        expected = {2: 'alaaeddin', 3: 'stark-card'}
        relevant = set(expected) if opts['sync_existing'] or opts['stage_new'] else set()
        if opts['provider'] is not None:
            relevant.add(opts['provider'])
        actual = {api.id: api.provider for api in ThirdPartyAPI.objects.filter(id__in=relevant)}
        for provider_id in sorted(relevant):
            if actual.get(provider_id) != expected[provider_id]:
                raise CommandError(
                    f'Provider identity mismatch for configured ID {provider_id}; expected {expected[provider_id]}.'
                )
        allowed = list(ThirdPartyAPI.objects.filter(id__in=[2, 3], is_active=True))
        if opts['sync_existing']:
            for api in sorted(allowed, key=lambda x: 0 if x.id == 2 else 1):
                try:
                    result = ProductSynchronizationService.synchronize(api.id)
                except ProductSyncBusy:
                    self.stdout.write(f'API {api.id}: sync already running; skipped')
                    continue
                self.stdout.write(f'API {api.id}: sync result {result.get("success")}, code={result.get("error_code", "OK")}')

        sections = list(Section.objects.filter(is_active=True).select_related('father_section'))
        ext_products = list(ExternalProduct.objects.filter(api_config_id__in=[2, 3]).select_related('api_config').order_by('api_config_id', 'id'))
        # Build cross-provider identity from the FULL catalog, even when output is filtered.
        full_products = ext_products
        if opts['provider']:
            ext_products = [e for e in full_products if e.api_config_id == opts['provider']]
        existing_local = set(Product.objects.filter(external_product_id__isnull=False).values_list('external_product_id', flat=True))
        existing_store = set(StoreProduct.objects.values_list('external_product_id', flat=True))
        # Cross-provider identical names are *potential* duplicates; never auto-publish them.
        alaa_products = [e for e in full_products if e.api_config_id == 2]
        alaa_names = {normalized(e.name) for e in alaa_products}
        alaa_identities = {i for e in alaa_products if (i := service_identity(e))}
        alaa_families = {f for e in alaa_products if (f := family(e.name))}
        local_names = {normalized(n) for n in Product.objects.values_list('name_ar', flat=True)}
        local_names.update(normalized(n) for n in StoreProduct.objects.values_list('name', flat=True))
        rows = []
        counts = Counter()
        # Staging is deliberately restricted to one explicitly chosen source.
        # The recurring --sync-existing timer does not use --stage-new.
        if opts['stage_new'] and opts['provider'] != 2:
            raise CommandError('Safe staging currently requires --provider 2 (Alaeddin only).')

        for ext in ext_products:
            section = None
            has_product = ext.id in existing_local
            has_store = ext.id in existing_store
            if has_product:
                result = 'LINKED'
            elif ext.api_config_id == 3 and (conflict := cross_provider_conflict(
                    ext, alaa_names, alaa_identities, alaa_families)):
                result = conflict
            elif normalized(ext.name) in local_names and not has_store:
                result = 'POTENTIAL_DUPLICATE_LOCAL'
            elif ext.provider_status != 'active' or not ext.is_active or ext.administrator_disabled:
                result = 'PROVIDER_UNAVAILABLE'
            else:
                section = section_for(ext, sections)
                if has_store:
                    # A partial prior draft is only safe to complete if its
                    # single StoreProduct is disabled by the administrator.
                    existing = list(StoreProduct.objects.filter(external_product=ext))
                    if (len(existing) == 1 and not existing[0].is_active
                            and existing[0].administrator_disabled
                            and section and existing[0].section_id == section.id):
                        result = 'READY_TO_COMPLETE_DRAFT'
                    else:
                        result = 'LINKED_STORE_ONLY_REVIEW'
                else:
                    result = 'READY_TO_STAGE' if section else 'REVIEW_SECTION'

            if result in {'READY_TO_STAGE', 'READY_TO_COMPLETE_DRAFT'}:
                # The remote wallet hint is *not* proof of sale price or cost
                # currency; it is used ONLY for disabled, review-only drafts.
                data = ext.external_data or {}
                original = data.get('original_data') or {}
                if not isinstance(original, dict):
                    original = {}
                wallet = data.get('allowed_wallet') or original.get('allowed_wallet')
                currency = {'USD': 'USD', 'SYR': 'SYP'}.get(str(wallet).strip().upper())
                options = provider_options(ext)
                quantity = original.get('quantity') or {}
                if not isinstance(quantity, dict):
                    quantity = {}
                enabled_raw = quantity.get('enabled', data.get('quantity_enabled', False))
                enabled = str(enabled_raw).strip().lower() in {'true', '1', 'yes'}
                bounds = None
                if options:
                    kind = 'customization_based'
                elif enabled:
                    kind = 'amount_based'
                    try:
                        minimum = Decimal(str(quantity.get('min', data.get('quantity_min'))))
                        maximum = Decimal(str(quantity.get('max', data.get('quantity_max'))))
                        if (not minimum.is_finite() or not maximum.is_finite()
                                or minimum <= 0 or maximum < minimum):
                            raise ValueError('invalid amount bounds')
                        bounds = (minimum, maximum)
                    except (InvalidOperation, ValueError, TypeError):
                        result = 'REVIEW_QUANTITY'
                else:
                    # Not a certified fixed-price API contract: 1 is merely
                    # a disabled draft placeholder requiring explicit review.
                    kind = 'amount_based'
                    bounds = (Decimal('1'), Decimal('1'))
                try:
                    cost = Decimal(str(ext.base_price))
                    if not cost.is_finite() or cost <= 0:
                        raise ValueError('invalid base_price')
                except (InvalidOperation, ValueError, TypeError):
                    result = 'REVIEW_PRICE'
                if not currency:
                    result = 'REVIEW_CURRENCY'

                if opts['stage_new'] and result in {'READY_TO_STAGE', 'READY_TO_COMPLETE_DRAFT'}:
                    with transaction.atomic():
                        locked = ExternalProduct.objects.select_for_update().get(pk=ext.pk)
                        if (locked.api_config_id != 2 or not locked.api_config.is_active
                                or locked.provider_status != 'active' or not locked.is_active
                                or locked.administrator_disabled):
                            result = 'PROVIDER_UNAVAILABLE'
                        elif Product.objects.filter(external_product=locked).exists():
                            result = 'LINKED_CONCURRENTLY'
                        else:
                            stores = list(StoreProduct.objects.select_for_update().filter(external_product=locked))
                            if stores:
                                if (len(stores) != 1 or stores[0].section_id != section.id
                                        or stores[0].is_active or not stores[0].administrator_disabled
                                        or stores[0].currency != currency):
                                    result = 'REVIEW_EXISTING_STORE'
                                else:
                                    store = stores[0]
                            else:
                                # Cost is not a validated selling price; keep
                                # the draft hard-disabled until manual approval.
                                store = StoreProduct.objects.create(
                                    section=section, external_product=locked, name=locked.name,
                                    description=locked.description or '', price=cost, currency=currency,
                                    provider_status=locked.provider_status, is_active=False,
                                    administrator_disabled=True,
                                )
                            if result not in {'PROVIDER_UNAVAILABLE', 'LINKED_CONCURRENTLY', 'REVIEW_EXISTING_STORE'}:
                                kwargs = dict(
                                    section=section, external_product=locked, api_config=locked.api_config,
                                    name_ar=locked.name, name_en=locked.name,
                                    description_ar=locked.description or '', description_en=locked.description or '',
                                    product_type=kind, currency=currency, base_price=store.price,
                                    is_active=False, administrator_disabled=True,
                                    provider_status=locked.provider_status,
                                )
                                if kind == 'customization_based':
                                    kwargs['customization_options'] = ','.join(str(x) for x in options)
                                elif bounds:
                                    kwargs['min_amount'], kwargs['max_amount'] = bounds
                                Product.objects.create(**kwargs)
                                result = 'STAGED_DISABLED_REVIEW_REQUIRED'
                                existing_local.add(ext.id)
                                existing_store.add(ext.id)
                                local_names.add(normalized(ext.name))

            counts[result] += 1
            rows.append({'provider_id': ext.api_config_id, 'external_db_id': ext.id,
                         'external_id': ext.external_id, 'name': ext.name, 'status': result,
                         'section_id': section.id if section else '', 'section': str(section) if section else ''})
        if opts['report']:
            with open(opts['report'], 'w', newline='', encoding='utf-8-sig') as f:
                writer = csv.DictWriter(f, fieldnames=rows[0].keys() if rows else ['status'])
                writer.writeheader()
                writer.writerows(rows)
            self.stdout.write(f'CSV: {opts["report"]}')
        self.stdout.write('=== CATALOG SUMMARY ===')
        for status, count in sorted(counts.items()):
            self.stdout.write(f'{status}: {count}')
        for row in [r for r in rows if r['status'] not in ('LINKED',)][:max(0, opts['max_lines'])]:
            self.stdout.write(f"API={row['provider_id']} EXT={row['external_id']} {row['status']} SECTION={row['section_id']} {row['name'][:55]}")
        self.stdout.write('NO NEW PRODUCT HAS BEEN ENABLED FOR PURCHASE')
