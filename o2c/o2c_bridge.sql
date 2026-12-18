-- Order-to-Cash bridge: PO -> Invoice -> Credit Memo -> GRN, for Birbal.
-- Materialised views, refreshed by public.o2c_refresh_bridge() (o2c/o2c_refresh.sql) on the pg_cron beats and after each BC sync.
-- Window: posted sales invoices from FY27 (posting date >= 2026-04-01), which is also where bc_posted_sales_invoice_lines begins.
-- Credit memos are dated and windowed by their DOCUMENT date, the same basis as effective_date in the sales register
-- (MIS, net sales, COGS, P&L); the ledger posting date is kept alongside only for G/L reconciliation.

drop materialized view if exists public.o2c_bridge cascade;
drop materialized view if exists public.o2c_credit_memos cascade;
drop materialized view if exists public.o2c_grn_matched cascade;
drop materialized view if exists public.o2c_invoice_lines cascade;
drop materialized view if exists public.o2c_invoice_hdr cascade;
drop materialized view if exists public.o2c_grn_lines cascade;

-- ------------------------------------------------------------------ 1. invoice headers, FY27, with PO cleaning and cancellation links
create materialized view public.o2c_invoice_hdr as
with h as (
    select h."No" as invoice_no, h."Sell_to_Customer_No" as customer_no, h."Sell_to_Customer_Name" as customer_name, h."Ship_to_Code" as ship_to_code,
           nullif(h."Order_No", '') as so_no, h."External_Document_No" as po_number_raw,
           regexp_replace(replace(coalesce(h."External_Document_No", ''), U&'\FFFD', ''), '[^A-Za-z0-9]+$', '') as po_number,
           h."Posting_Date" as invoice_date, coalesce(h."Cancelled", false) as cancelled, h."Location_Code" as warehouse_code, h."AmountToCustomer" as invoice_amount,
           upper(regexp_replace(h."No", '[^A-Za-z0-9]', '', 'g')) as inv_norm,
           substring(h."No" from '^[0-9]{2}([A-Z]{3})-') as branch, substring(h."No" from '-([0-9]{5})$') as num5
    from public.bc_posted_sales_invoice_excel h
    where h."Posting_Date" >= date '2026-04-01'
),
cm as (
    select "Applies_to_Doc_No" as invoice_no, min("No") as cancellation_cm_no
    from public.bc_posted_sales_credit_memo where (coalesce("Corrective", false) or coalesce("Correction", false)) and "Applies_to_Doc_Type" = 'Invoice' group by 1
),
-- 2026-11-27 (Birbal 380): the replacement links as one self-join per customer x PO. They were two correlated
-- sub-selects over h -- a scan of every invoice for each invoice, ~13 of the bridge's ~16 minutes. Same rule, same result.
rl as (
    select h.invoice_no,
           min(r.invoice_no) filter (where not r.cancelled and r.invoice_date >= h.invoice_date) as replacement_invoice_no,
           max(r.invoice_no) filter (where r.cancelled and r.invoice_date <= h.invoice_date) as replaces_invoice_no
    from h join h r on r.customer_no = h.customer_no and r.po_number = h.po_number and r.invoice_no <> h.invoice_no
    group by h.invoice_no
)
select h.*,
       upper(h.po_number) as po_number_u,
       h.po_number_raw <> h.po_number as po_suffixed,
       case when h.cancelled then 'CANCELLED' else 'LIVE' end as invoice_status,
       cm.cancellation_cm_no,
       rl.replacement_invoice_no,
       rl.replaces_invoice_no,
       coalesce(rc.po_invoice_pattern, 'ONE_PO_ONE_INVOICE') as po_invoice_pattern, rc.platform, rc.search_name, rc.grn_feed as expected_grn_feed
from h
left join cm on cm.invoice_no = h.invoice_no
left join rl on rl.invoice_no = h.invoice_no
left join public.ref_customer_invoicing rc on rc.customer_no = h.customer_no;
create unique index on public.o2c_invoice_hdr (invoice_no);
create index on public.o2c_invoice_hdr (inv_norm);
create index on public.o2c_invoice_hdr (branch, num5);
create index on public.o2c_invoice_hdr (customer_no, po_number);
create index on public.o2c_invoice_hdr (customer_no, po_number_u);

-- ------------------------------------------------------------------ 2. invoice item lines, one row per invoice x item
-- item codes are normalised through item_rename_map: the ERP still posts ~7% of lines under the old FG code of a renamed item
create materialized view public.o2c_invoice_lines as
select l."Document_No" as invoice_no, coalesce(r.new_no, l."No") as erp_item_no, min(l."Line_No") as line_no,
       sum(l."Quantity") as invoiced_qty, max(l."Purchase_Order_Quantity") as po_qty, max(l."Unit_Price") as unit_price, sum(l."Line_Amount") as invoiced_value,
       max(l."Purchase_Order_No") as po_number_line, string_agg(distinct l."No", ', ') as erp_item_no_raw
from public.bc_posted_sales_invoice_lines l
left join warehouse.item_rename_map r on r.old_no = l."No"
where l."Type" = 'Item' and l."Document_No" in (select invoice_no from public.o2c_invoice_hdr)
group by 1, 2;
create unique index on public.o2c_invoice_lines (invoice_no, erp_item_no);
create index on public.o2c_invoice_lines (erp_item_no);

-- ------------------------------------------------------------------ 3. GRN feeds, one shape
create materialized view public.o2c_grn_lines as
with raw as (
    select 'hot_grn' as feed, g.id, 'Blinkit' as platform, array['C00524'] as customer_nos, g.po_number as po, null::text as inv, null::text as grn_no, null::date as grn_date,
           g.item_code::text as feed_item_code, 'Blinkit' as map_platform, g.quantity_grn as received_qty, g.quantity_po as ordered_qty, null::numeric as rejected_qty, null::text as reject_reason, g.source_file
    from public.hot_grn g
    union all
    select 'hyperpure_grn', g.id, 'Blinkit', array['C00063'], g.po_number, g.vendor_invoice_number, null, g.grn_date, g.product_no::text, 'Blinkit ZHPL', g.grn_qty, g.qty_ordered, g.damaged_qty, case when coalesce(g.damaged_qty, 0) > 0 then 'damaged' end, g.source_file
    from public.hyperpure_grn g
    union all
    select 'instamart_grn', g.id, 'Instamart', array['C00152', 'C00153', 'C00154', 'C00156', 'C00157'], g.po_number, g.invoice_no, g.grn_no, g.grn_date, g.sku_code::text, 'Instamart', g.recv_qty, g.exp_qty, null, null, g.source_file
    from public.instamart_grn g
    union all
    select 'milkbasket_grn', g.id, 'Milkbasket', array['C00035'], g.po_number, g.vendor_invoice_number, g.grn_number, g.grn_date, g.article::text, 'Milkbasket', g.accepted_qty, g.received_qty, null, null, g.source_file
    from public.milkbasket_grn g
    union all
    -- Reliance's GRN PDFs carry every line in raw_data (article, challan / received / accepted qty), item-level since
    -- 2026-09-23. Metro Cash & Carry (Reliance-owned) arrives in the same feed, told apart by its shipping address, and
    -- uses the same article catalogue, so both map through the Milkbasket item map.
    select 'reliance_grn', g.id,
           case when g.shipping_address ilike '%metro%' then 'Metro' else 'Reliance' end,
           case when g.shipping_address ilike '%metro%' then array['C00356'] else array['C00035'] end,
           g.po_number, g.vendor_invoice_number, g.grn_number, g.grn_date,
           g.raw_data->>'article', 'Milkbasket', (g.raw_data->>'accepted_qty')::numeric, (g.raw_data->>'challan_qty')::numeric,
           nullif(greatest((g.raw_data->>'challan_qty')::numeric - (g.raw_data->>'accepted_qty')::numeric, 0), 0), null, g.source_file
    from public.reliance_grn g
    -- a GRN the Milkbasket loader also picked up (the same GRN number, or the same invoice under another GRN number)
    -- stays with milkbasket_grn: counted twice it doubled the receipt of 308 lines. A GRN from before FY27, or quoting an
    -- FY26 invoice (26BLR-06421), is left out: the 5-digit-core match ignores the year and pinned last year's receipts on
    -- this year's 27BLR-06421 (header-only it was harmless; with quantities it doubled the receipt).
    where not exists (select 1 from public.milkbasket_grn mb where mb.grn_number = g.grn_number or mb.vendor_invoice_number = g.vendor_invoice_number)
      and g.grn_date >= date '2026-04-01' and coalesce(g.vendor_invoice_number, '') !~ '^26'
    union all
    select 'nb_grn', g.id, 'Nature''s Basket', array['C00026'], g.po_no, g.invoice_no, g.grn_no, g.grn_date, g.article_code::text, 'Nature''s Basket', g.accepted_quantity, g.received_quantity, g.rejected_quantity, null, g.source_file
    from public.nb_grn g
    union all
    select 'mraws_grn', g.id, 'More Retail', array['C00049'], g.po_number, g.vendor_invoice_number, null, g.grn_date, g.sku::text, 'More Retail', g.rcv_qty, g.ord_qty, null, null, g.source_file
    from public.mraws_grn g
    union all
    select 'mrgrn_grn', g.id, 'More Retail', array['C00049'], g.po_number, g.vendor_invoice_number, null, g.grn_date, g.sku::text, 'More Retail', g.rcv_qty, g.ord_qty, null, null, g.source_file
    from public.mrgrn_grn g
    union all
    select 'bb_alert_grn', g.id, 'BigBasket', array['C00005'], g.po_no, g.invoice_no, g.grn_no, g.grn_timestamp::date, g.sku_code::text, 'BigBasket', g.accepted_quantity, null, g.rejected_quantity, nullif(g.rejected_reason, '0'), g.source_file
    from public.bb_alert_grn g
    union all
    select 'bb_net_grn', g.id, 'BigBasket', array['C00005'], g.pono, g.invoiceno, g.grnno, g.invoicedate::date, g.skucode::text, 'BigBasket', g.quantity, null, null, null, g.source_file
    from public.bb_net_grn g
    union all
    -- Flipkart Minutes = platform 'Flipkart Quick' (Keyur, 2026-10-19: "there is not Flipkart, everything is Flipkart Minutes").
    -- GRN documents arrive under Flipkart's name while the ERP invoices Flipkart India itself (C00048) or a fulfilment partner
    -- (63IDEAS/Ninjacart, PRR, Fatema, Cropbasket, Mulyam, SL Veggies, Shri Balaji, Agromol, Shreyash), so every feed is matched on
    -- PO number across the whole family. The family is whoever Birbal's warehouse.channel_map tags 'Flipkart Quick' (its FLIPKART
    -- search-name rule plus channel_map_overrides, Birbal migration 185): a new partner needs an override row there, nothing here.
    -- Item codes map through ref_platform_item_map platform 'Flipkart Quick' (FSNs); the two description-only feeds map nothing.
    select 'flipkart_cb_grn', g.id, 'Flipkart Quick', array(select customer_no from warehouse.channel_map where platform = 'Flipkart Quick'), g.po_number, null, null, g.expected_delivery_date::date, g.item_description, 'Flipkart Quick', g.grn_quantity, g.po_quantity, null, null, g.source_file
    from public.flipkart_cb_grn g
    union all
    select 'flipkart_ppr_grn', g.id, 'Flipkart Quick', array(select customer_no from warehouse.channel_map where platform = 'Flipkart Quick'), null, coalesce(g.supplier_invoice_number, g.invoice_number), null, g.invoice_date::date, g.description_of_goods, 'Flipkart Quick', g.quantity, null, null, null, g.source_file
    from public.flipkart_ppr_grn g
    union all
    select 'fatema_grn', g.id, 'Flipkart Quick', array(select customer_no from warehouse.channel_map where platform = 'Flipkart Quick'), g.po_number, null, g.bill_no, g.bill_date::date, coalesce(g.fsn_no, g.item_code), 'Flipkart Quick', g.quantity, null, null, null, g.source_file
    from public.fatema_grn g
    union all
    select 'slveggies_grn', g.id, 'Flipkart Quick', array(select customer_no from warehouse.channel_map where platform = 'Flipkart Quick'), g.po_number, g.invoice_number, g.bill_number, g.bill_date::date, g.fsn_number, 'Flipkart Quick', coalesce(g.grn_quantity, g.received_quantity), g.indent_quantity, g.return_quantity, null, g.source_file
    from public.slveggies_grn g
    union all
    -- Zepto: portal PO report pasted into a Google Sheet (sheet_grn_loader). One row per PO x SKU. A closed line's GRN quantity is final;
    -- an open line (PENDING_GRN / ASN_CREATED) counts once Zepto has booked a GRN quantity on it (2026-10-28, Keyur: 300 lines on
    -- March-April POs still read PENDING_GRN with the full quantity booked and no short credit raised, yet showed as fully short)
    select 'zepto_grn', g.id, 'Zepto', array(select customer_no from warehouse.channel_map where platform = 'Zepto'), g.po_no, null, null, null, lower(g.sku), 'Zepto',
           case when g.status in ('COMPLETED', 'GRN_DONE', 'EXPIRED', 'CANCELLED') or g.grn_quantity > 0 then g.grn_quantity end, g.qty, null,
           case when g.status in ('PENDING_ACKNOWLEDGEMENT', 'ASN_CREATED', 'PENDING_GRN') and g.grn_quantity > 0 then 'grn booked, portal status ' || g.status
                when g.status in ('PENDING_ACKNOWLEDGEMENT', 'ASN_CREATED', 'PENDING_GRN') then 'grn pending (' || g.status || ')' when g.status in ('EXPIRED', 'CANCELLED') then lower(g.status) end, g.source_file
    from public.zepto_grn g
    union all
    -- Amazon Vendor Central receipts pasted into a Google Sheet (sheet_grn_loader). One row per PO x ASIN. Only a Closed PO's
    -- received quantity is final; an open PO (Unconfirmed, Confirmed) counts once Amazon has received something on the line.
    -- Until 2026-10-31 a Confirmed line with 0 received counted as 0 received: 13 POs invoiced 29-30 Oct read fully short
    -- (6,696 units, Rs 6.0 L) the day after billing. Closed with 0 received stays short: Amazon closed the PO with nothing
    -- booked, and most such lines carry an SHGRN memo.
    select 'amazon_grn', g.id, 'Amazon', array(select customer_no from warehouse.channel_map where platform = 'Amazon'), g.po_number, nullif(g.invoice_number, ''), null, g.invoice_date, g.asin, 'Amazon',
           case when g.invoice_status = 'Closed' or g.received_quantity > 0 then g.received_quantity end, g.invoice_quantity, g.shortage_quantity,
           case when g.invoice_status <> 'Closed' and g.received_quantity > 0 then 'grn booked, portal status ' || g.invoice_status
                when g.invoice_status <> 'Closed' then 'not yet received (' || coalesce(g.invoice_status, 'no status') || ')'
                when coalesce(g.has_shortage, '') <> '' then 'shortage: ' || g.has_shortage end, g.source_file
    from public.amazon_grn g
    union all
    -- Flipkart Minutes (hyperlocal) seller-portal PO report, pasted into the FLIPKART QUICK tab of the Amazon workbook
    -- (sheet_grn_loader, 2026-10-16). One row per PO x FSN; the FLS... PO is our External_Document_No on C00048. Only
    -- CLOSED / CANCELLED lines are final: an open PO (APPROVED) is left out so its invoice stays "GRN pending"
    -- instead of reading as short. A CANCELLED line received nothing.
    -- Owner 2026-12-09: from mid-Nov 2026 Flipkart stopped closing received POs (they sit APPROVED, then DORMANT). An
    -- APPROVED line is final too once its PO is DORMANT or past its expiry date (IST) with nothing receiving or in
    -- transit: Flipkart receives nothing more against an expired PO.
    select 'flipkart_quick_grn', g.id, 'Flipkart Quick', array(select customer_no from warehouse.channel_map where platform = 'Flipkart Quick'), g.po_id, null, null, null, g.product_id, 'Flipkart Quick',
           coalesce(g.received_quantity, 0), g.ordered_quantity, nullif(g.rejected_quantity, 0),
           case when g.po_item_status = 'CANCELLED' then 'po cancelled' when coalesce(g.rejected_quantity, 0) > 0 then 'rejected' end, g.source_file
    from public.flipkart_quick_grn g
    where g.po_item_status in ('CLOSED', 'CANCELLED')
       or (g.po_item_status = 'APPROVED'
           and (g.po_status = 'DORMANT' or g.expiry_date < (now() at time zone 'Asia/Kolkata')::date)
           and coalesce(g.receiving_in_progress_quantity, 0) = 0 and coalesce(g.in_transit_quantity, 0) = 0)
),
split as (
    select r.*, upper(regexp_replace(replace(coalesce(r.po, ''), U&'\FFFD', ''), '[^A-Za-z0-9]+$', '')) as po_number,   -- upper: Cropbasket's portal writes 682026.dbe.po.10, the ERP 682026.DBE.PO.10
           trim(c.cand) as invoice_ref
    from raw r
    left join lateral regexp_split_to_table(coalesce(r.inv, ''), '\s*[,;&]\s*|\s+and\s+') as c(cand) on true
)
select s.feed, s.id as grn_row_id, s.platform, s.customer_nos, s.po_number, s.inv as invoice_ref_raw, s.invoice_ref,
       upper(regexp_replace(s.invoice_ref, '[^A-Za-z0-9]', '', 'g')) as cand_norm,
       (regexp_match(upper(regexp_replace(s.invoice_ref, '/.*$', '')), '(?:[0-9]{2}\s*)?([A-Z]{3})\s*-?\s*0*([0-9]{3,5})(?![0-9])'))[1] as cand_branch,
       lpad((coalesce(regexp_match(upper(regexp_replace(s.invoice_ref, '/.*$', '')), '(?:[0-9]{2}\s*)?[A-Z]{3}\s*-?\s*0*([0-9]{3,5})(?![0-9])'), regexp_match(s.invoice_ref, '^0*([0-9]{3,5})$')))[1], 5, '0') as cand_num5,
       s.grn_no, s.grn_date, s.feed_item_code, coalesce(r.new_no, m.erp_item_no) as erp_item_no, s.received_qty, s.ordered_qty, s.rejected_qty, s.reject_reason, s.source_file,
       row_number() over (partition by s.feed, s.po_number, s.inv, s.grn_no, s.feed_item_code, s.grn_date, s.received_qty order by s.id) as dup_seq
from split s
left join public.ref_platform_item_map m on m.platform = s.map_platform and lower(m.platform_sku_code) = lower(s.feed_item_code) and m.erp_item_no is not null
left join warehouse.item_rename_map r on r.old_no = m.erp_item_no;
create index on public.o2c_grn_lines (cand_norm);
create index on public.o2c_grn_lines (cand_branch, cand_num5);
create index on public.o2c_grn_lines (po_number);
create index on public.o2c_grn_lines (feed, grn_row_id);

-- ------------------------------------------------------------------ 4. resolve each GRN line to an invoice (cascade)
-- Invoice number first, PO as the fallback (2026-09-09, Keyur). The partner sometimes keys
-- the WRONG invoice number against a PO -- Blinkit ZHPL quoted '27BLR-02870-01' on PO
-- CPCKA27-PO-3555778, which is our 27BLR-03550 -- and the number match then hands the
-- receipt to the wrong invoice: 27BLR-02870 read 196 units received against 98 invoiced
-- (GRN_FULL, 98 excess) while 27BLR-03550 read NOT_FOUND.
--
-- The guard therefore sits on priority 3 (invoice_core) ONLY, not on priority 1
-- (invoice_exact). That split is not a guess -- it is what the data says. Of the 935 rows
-- where a number match contradicts the feed's own PO:
--   * all 892 invoice_exact ones quote our invoice number VERBATIM (nb_grn 503, reliance_grn
--     242, instamart_grn 61, hyperpure_grn 40, milkbasket_grn 35, mraws_grn 11). There the
--     number is right and the PO is the unreliable side: the feed truncates it (NB sends
--     9200435706 for our 92004357060) or our External_Document_No is not the partner's PO at
--     all (Reliance 58910, Instamart 5015631). Overriding those with the PO moved 30 Nature's
--     Basket invoices to NOT_FOUND and ADDED 1,234 units of false excess -- measured, rejected.
--   * all 43 invoice_core ones (hyperpure 26, instamart 17) quote something that is NOT one of
--     our numbers, so the 5-digit-core guess is the weakest evidence in the cascade and a PO
--     that resolves to a real invoice beats it.
-- Priority 2 (invoice_core+po) already required PO equality; this is the same test on 3.
--
-- Two more guards (2026-10-29, Keyur: Instamart MBDPO32707 / our 27BLR-09889 read short on every line).
--   * Invoice numbers restart every financial year, and the 5-digit core drops the year: last year's GRN
--     CHN000024576 (CHNPO13468, quoting 26BLR-09889, Oct 2025) landed on our 27BLR-09889 (Oct 2026), which
--     then read ITEM_NOT_IN_GRN on all 18 lines (Rs 2.27 L, real short Rs 7.6 K). Priorities 2 and 3 now
--     refuse a GRN dated more than 3 days BEFORE the invoice -- a receipt cannot precede the bill. Measured:
--     198 invoices (Instamart 69, Hyperpure 59, BB alert 35, Milkbasket 32, BB Net 2, NB 1) carried an
--     earlier year's GRN this way, ~Rs 7.7 L of false short and ~64k units of false excess.
--   * Priority 1 had no customer test. Instamart keyed 27BLR-09009 (our Namdhari invoice) on GRN
--     MBD000057456 for MBDPO32707, so Namdhari's invoice took Instamart's receipt. An exact number now
--     needs the invoice's customer to be one of the feed's customers OR the feed's PO to agree (Metro and
--     Reliance Cash & Carry ride in reliance_grn and carry the same PO; the PO test keeps them). The
--     2026-09-09 finding above still stands: within the feed's own customers the number beats the PO.
create materialized view public.o2c_grn_matched as
select g.*, r.invoice_no, r.match_method
from public.o2c_grn_lines g
left join lateral (
    select c.invoice_no, c.match_method from (
        select h.invoice_no, 1 as pri, 'invoice_exact' as match_method from public.o2c_invoice_hdr h where g.cand_norm <> '' and h.inv_norm = g.cand_norm
           and (h.customer_no = any(g.customer_nos) or (g.po_number <> '' and h.po_number_u = g.po_number))
        union all
        select h.invoice_no, 2, 'invoice_core+po' from public.o2c_invoice_hdr h
         where g.cand_num5 is not null and h.num5 = g.cand_num5 and (g.cand_branch is null or h.branch = g.cand_branch) and g.po_number <> '' and h.po_number_u = g.po_number and h.customer_no = any(g.customer_nos)
           and (g.grn_date is null or g.grn_date >= h.invoice_date - 3)
        union all
        select h.invoice_no, 3, 'invoice_core' from public.o2c_invoice_hdr h
         where g.cand_num5 is not null and g.cand_branch is not null and h.num5 = g.cand_num5 and h.branch = g.cand_branch and h.customer_no = any(g.customer_nos)
           and (g.grn_date is null or g.grn_date >= h.invoice_date - 3)
           and (select count(*) from public.o2c_invoice_hdr x where x.num5 = g.cand_num5 and x.branch = g.cand_branch and x.customer_no = any(g.customer_nos)) = 1
           and (g.po_number = '' or h.po_number_u = g.po_number
                or not exists (select 1 from public.o2c_invoice_hdr x
                               where x.po_number_u = g.po_number and x.customer_no = any(g.customer_nos) and not x.cancelled))
        union all
        select h.invoice_no, 4, 'po_unique' from public.o2c_invoice_hdr h
         where g.po_number <> '' and h.po_number_u = g.po_number and h.customer_no = any(g.customer_nos) and not h.cancelled
           and (select count(*) from public.o2c_invoice_hdr x where x.po_number_u = g.po_number and x.customer_no = any(g.customer_nos) and not x.cancelled) = 1
        union all
        select h.invoice_no, 5, 'po+item+qty' from public.o2c_invoice_hdr h join public.o2c_invoice_lines l on l.invoice_no = h.invoice_no
         where g.po_number <> '' and h.po_number_u = g.po_number and h.customer_no = any(g.customer_nos) and not h.cancelled
           and g.erp_item_no is not null and l.erp_item_no = g.erp_item_no and g.received_qty is not null and l.invoiced_qty = g.received_qty
        union all
        select h.invoice_no, 6, 'po+item+date' from public.o2c_invoice_hdr h join public.o2c_invoice_lines l on l.invoice_no = h.invoice_no
         where g.po_number <> '' and h.po_number_u = g.po_number and h.customer_no = any(g.customer_nos) and not h.cancelled
           and g.erp_item_no is not null and l.erp_item_no = g.erp_item_no and h.invoice_date <= coalesce(g.grn_date, h.invoice_date)
        union all
        select h.invoice_no, 7, 'po_ambiguous' from public.o2c_invoice_hdr h
         where g.po_number <> '' and h.po_number_u = g.po_number and h.customer_no = any(g.customer_nos) and not h.cancelled
    ) c
    join public.o2c_invoice_hdr hh on hh.invoice_no = c.invoice_no
    order by c.pri, hh.invoice_date desc, c.invoice_no
    limit 1
) r on true;
create index on public.o2c_grn_matched (invoice_no, erp_item_no);
create index on public.o2c_grn_matched (feed, grn_row_id);

-- ------------------------------------------------------------------ 5. credit memos, FY27, categorised and linked to an invoice
-- credit_memo_date is the memo's DOCUMENT date (2026-09-11): the sales register attributes every memo by it
-- (effective_date), so the O2C side must too or the two disagree on the month of 742 memos / Rs 4.09 cr.
-- The FY27 window is on the same date; the 389 memos it drops (posted FY27, document-dated FY26) link to no FY27 invoice.
create materialized view public.o2c_credit_memos as
with c as (
    select cm."No" as credit_memo_no, cm."Sell_to_Customer_No" as customer_no, cm."Sell_to_Customer_Name" as customer_name,
           coalesce(cm."Document_Date", cm."Posting_Date") as credit_memo_date,
           coalesce(cm."AmountToCustomer", 0) as credit_memo_amount, nullif(cm."Sales_Return_Reason_Code", '') as reason_code,
           coalesce(cm."Corrective", false) or coalesce(cm."Correction", false) as is_cancellation,
           nullif(cm."Applies_to_Doc_No", '') as applies_to_doc_no, cm."Applies_to_Doc_Type" as applies_to_doc_type,
           nullif(cm."External_Document_No", '') as external_document_no, nullif(cm."PRN_Document_No", '') as prn_document_no, cm."PRN_Document_Date" as prn_document_date,
           cm."Location_Code" as warehouse_code, cm."Posting_Date" as ledger_posting_date
    from public.bc_posted_sales_credit_memo cm where coalesce(cm."Document_Date", cm."Posting_Date") >= date '2026-04-01'
)
select c.*,
       case when c.is_cancellation then 'INVOICE_CANCELLATION'
            when c.reason_code = 'SHGRN' then 'SHORT_GRN'
            when c.reason_code = 'EXP' then 'EXPIRY_RETURN'
            when c.reason_code = 'DMG' then 'DAMAGE'
            when c.reason_code = 'INC' then 'INC'
            when c.reason_code = 'FR' then 'FR'
            when c.reason_code = 'RECO-CN' then 'RECONCILIATION'
            when c.reason_code = 'CAPPING RT' then 'CAPPING_RETURN'
            else coalesce(c.reason_code, 'UNSPECIFIED') end as category,
       r.invoice_no, r.link_method,
       coalesce(h.po_number, regexp_replace(replace(coalesce(c.external_document_no, ''), U&'\FFFD', ''), '[^A-Za-z0-9]+$', '')) as po_number,
       h.platform
from c
left join lateral (
    select x.invoice_no, x.link_method from (
        select h1.invoice_no, 1 as pri, 'applies_to' as link_method from public.o2c_invoice_hdr h1 where c.applies_to_doc_type = 'Invoice' and h1.invoice_no = c.applies_to_doc_no
        union all
        select h2.invoice_no, 2, 'document_ref' from public.o2c_invoice_hdr h2
         where h2.inv_norm in (upper(regexp_replace(regexp_replace(coalesce(c.external_document_no, ''), '/.*$', ''), '[^A-Za-z0-9]', '', 'g')),
                               upper(regexp_replace(regexp_replace(coalesce(c.prn_document_no, ''), '/.*$', ''), '[^A-Za-z0-9]', '', 'g')))
        union all
        select h3.invoice_no, 3, 'po_unique' from public.o2c_invoice_hdr h3
         where h3.customer_no = c.customer_no and not h3.cancelled
           and h3.po_number = regexp_replace(replace(coalesce(c.external_document_no, ''), U&'\FFFD', ''), '[^A-Za-z0-9]+$', '') and h3.po_number <> ''
           and (select count(*) from public.o2c_invoice_hdr y where y.customer_no = c.customer_no and not y.cancelled and y.po_number = h3.po_number) = 1
    ) x order by x.pri, x.invoice_no limit 1
) r on true
left join public.o2c_invoice_hdr h on h.invoice_no = r.invoice_no;
create unique index on public.o2c_credit_memos (credit_memo_no);
create index on public.o2c_credit_memos (invoice_no);

-- ------------------------------------------------------------------ 6. the bridge: one row per invoice x item
create materialized view public.o2c_bridge as
with grn as (
    select m.invoice_no, m.erp_item_no,
           string_agg(distinct m.feed, ', ') as grn_feed,
           string_agg(distinct m.grn_no, ', ') filter (where m.grn_no is not null) as grn_nos,
           max(m.grn_date) as grn_date,
           sum(m.received_qty) filter (where m.erp_item_no is not null and m.dup_seq = 1) as grn_qty,
           sum(m.rejected_qty) filter (where m.dup_seq = 1) as grn_rejected_qty,
           count(*) filter (where m.dup_seq > 1) as grn_duplicate_rows,
           string_agg(distinct m.reject_reason, ', ') filter (where m.reject_reason is not null) as grn_reject_reason,
           min(m.match_method) as grn_match_method,
           bool_or(m.match_method = 'po_ambiguous') as grn_ambiguous
    from public.o2c_grn_matched m where m.invoice_no is not null
    group by 1, 2
),
grn_inv as (   -- invoice-level presence, plus whether the invoice's GRN rows are item-complete (every row mapped to an ERP item)
    select m.invoice_no, string_agg(distinct m.feed, ', ') as grn_feed, string_agg(distinct m.grn_no, ', ') filter (where m.grn_no is not null) as grn_nos, max(m.grn_date) as grn_date, min(m.match_method) as grn_match_method,
           count(*) filter (where m.feed_item_code is not null and m.erp_item_no is not null) as item_rows,
           count(*) filter (where m.feed_item_code is not null and m.erp_item_no is null) as unmapped_rows,
           count(*) filter (where m.feed_item_code is null) as header_only_rows,
           count(*) as grn_rows,
           count(*) filter (where m.received_qty is null and (m.reject_reason like 'grn pending (%' or m.reject_reason like 'not yet received%')) as pending_rows
    from public.o2c_grn_matched m where m.invoice_no is not null group by 1
),
shcm as (
    select cm.invoice_no, coalesce(r.new_no, coalesce(nullif(l."Item_No", ''), l."No")) as erp_item_no,
           string_agg(distinct cm.credit_memo_no, ', ') as shgrn_cm_nos, sum(l."Quantity") as shgrn_cm_qty, sum(l."Line_Amount") as shgrn_cm_value
    from public.o2c_credit_memos cm
    join public.bc_posted_sales_cr_memo_lines l on l."Document_No" = cm.credit_memo_no and l."Type" = 'Item'
    left join warehouse.item_rename_map r on r.old_no = coalesce(nullif(l."Item_No", ''), l."No")
    where cm.category = 'SHORT_GRN' and cm.invoice_no is not null
    group by 1, 2
),
shcm_inv as (
    select cm.invoice_no, string_agg(distinct cm.credit_memo_no, ', ') as shgrn_cm_nos, sum(cm.credit_memo_amount) as shgrn_cm_amount
    from public.o2c_credit_memos cm where cm.category = 'SHORT_GRN' and cm.invoice_no is not null group by 1
)
select h.po_number, h.po_number_raw, h.po_suffixed, h.platform, h.customer_no, h.customer_name, h.search_name as customer_search_name, h.po_invoice_pattern,
       h.ship_to_code, cl."Name" as ship_to_name, h.warehouse_code, h.so_no,
       h.invoice_no, h.invoice_date, h.invoice_status, h.cancellation_cm_no, h.replacement_invoice_no, h.replaces_invoice_no,
       l.erp_item_no, ic."Description" as item_name, ic."Item_Category_Code" as item_category,
       l.po_qty, l.invoiced_qty, l.unit_price, l.invoiced_value,
       coalesce(g.grn_feed, gi.grn_feed) as grn_feed, coalesce(g.grn_nos, gi.grn_nos) as grn_nos, coalesce(g.grn_date, gi.grn_date) as grn_date,
       g.grn_qty, g.grn_rejected_qty, g.grn_reject_reason, g.grn_duplicate_rows, coalesce(g.grn_match_method, gi.grn_match_method) as grn_match_method,
       cov.grn_coverage,
       case when cov.grn_coverage = 'ITEM_QTY' then greatest(l.invoiced_qty - g.grn_qty, 0) when cov.grn_coverage = 'ITEM_NOT_IN_GRN' then l.invoiced_qty end as short_qty,
       case when cov.grn_coverage = 'ITEM_QTY' then greatest(g.grn_qty - l.invoiced_qty, 0) end as excess_qty,
       case when cov.grn_coverage = 'ITEM_QTY' then round(greatest(l.invoiced_qty - g.grn_qty, 0) * l.unit_price, 2) when cov.grn_coverage = 'ITEM_NOT_IN_GRN' then round(l.invoiced_qty * l.unit_price, 2) end as short_value,
       coalesce(s.shgrn_cm_nos, si.shgrn_cm_nos) as shgrn_cm_nos, s.shgrn_cm_qty, s.shgrn_cm_value,
       case when h.cancelled then 'INVOICE_CANCELLED'
            when cov.grn_coverage = 'ITEM_QTY' then
                 case when g.grn_qty >= l.invoiced_qty then case when s.shgrn_cm_qty > 0 then 'CREDITED_WITHOUT_SHORTAGE' else 'GRN_FULL' end
                      when coalesce(s.shgrn_cm_qty, 0) >= l.invoiced_qty - g.grn_qty then 'SHORT_CREDITED'
                      when coalesce(s.shgrn_cm_qty, 0) > 0 then 'SHORT_PARTIALLY_CREDITED'
                      when si.invoice_no is not null then 'SHORT_CREDITED_AT_INVOICE_LEVEL'
                      else 'SHORT_CREDIT_PENDING' end
            when cov.grn_coverage = 'ITEM_NOT_IN_GRN' then
                 case when coalesce(s.shgrn_cm_qty, 0) >= l.invoiced_qty then 'SHORT_CREDITED'
                      when coalesce(s.shgrn_cm_qty, 0) > 0 then 'SHORT_PARTIALLY_CREDITED'
                      when si.invoice_no is not null then 'SHORT_CREDITED_AT_INVOICE_LEVEL'
                      else 'NOT_IN_GRN_CREDIT_PENDING' end
            when si.invoice_no is not null then 'CREDITED_NO_GRN_VISIBILITY'
            else 'GRN_NOT_AVAILABLE' end as credit_status
from public.o2c_invoice_hdr h
join public.o2c_invoice_lines l on l.invoice_no = h.invoice_no
left join grn g on g.invoice_no = h.invoice_no and g.erp_item_no = l.erp_item_no
left join grn_inv gi on gi.invoice_no = h.invoice_no
left join shcm s on s.invoice_no = h.invoice_no and s.erp_item_no = l.erp_item_no
left join shcm_inv si on si.invoice_no = h.invoice_no
cross join lateral (select case when h.cancelled then 'CANCELLED_INVOICE'
                                when g.grn_qty is not null then 'ITEM_QTY'
                                -- every GRN row of the invoice is still open with nothing booked (Zepto PENDING_* / ASN_CREATED,
                                -- Amazon Unconfirmed): GRN pending, not short (2026-10-28, Keyur, on 27BLR-09792 in the claims ledger)
                                when gi.invoice_no is not null and gi.pending_rows = gi.grn_rows then 'NOT_FOUND'
                                when gi.invoice_no is not null and gi.item_rows > 0 and gi.unmapped_rows = 0 and gi.header_only_rows = 0 then 'ITEM_NOT_IN_GRN'
                                when gi.invoice_no is not null then 'INVOICE_ONLY'
                                when h.expected_grn_feed is null then 'NO_FEED'
                                else 'NOT_FOUND' end as grn_coverage) cov
left join public.bc_item_card ic on ic."No" = l.erp_item_no
left join public.bc_ship_to_address cl on cl."Code" = h.ship_to_code;
create unique index on public.o2c_bridge (invoice_no, erp_item_no);
create index on public.o2c_bridge (po_number);
create index on public.o2c_bridge (customer_no, invoice_date);
create index on public.o2c_bridge (credit_status);

-- ------------------------------------------------------------------ refresh
-- public.o2c_refresh_bridge() / o2c_refresh_downstream() / o2c_refresh() live in o2c/o2c_refresh.sql since
-- 2026-11-20 (the refresh was split and timed per step). Apply that file after this one.

-- ------------------------------------------------------------------ Birbal surface
-- Birbal migration 031 (2026-09-08): platform is resolved at SHIP-TO level through
-- warehouse.channel_map_locations so Reliance Retail's Milkbasket locations and its
-- stores/DCs come out as two platforms. Keep this shape; a plain wrapper undoes it.
-- Birbal migration 035 (2026-09-09): an invoice carrying a credit memo with return
-- reason code INC is CANCELLED even though BC never set "Cancelled" on it (the
-- accounts team credits with reason INC instead of using the Correct action: 721
-- invoices, Rs 2.17 crore FY27, against 201 BC-flagged ones). invoice_status,
-- grn_coverage, credit_status and the short_* columns are overridden so a cancelled
-- line looks the same whichever way it was cancelled, and cancellation_kind /
-- cancellation_memo_no say which. Keep this too; a plain wrapper puts Rs 2.17 crore
-- of reversed billing back into every fill rate and pending list.
-- Birbal migration 169 (2026-10-13): a cancelled invoice is linked to the LIVE invoice raised
-- against the same PO in its place (warehouse.o2c_invoice_replacements, both cancellation kinds,
-- PO suffixes, open-PO customers only on ship-to + 3 days + 80% of the quantities). The bridge
-- sets replacement_invoice_no / replaces_invoice_no from it, gives a re-invoice the cancelled
-- invoice's po_number, and MOVES a GRN booked against the cancelled invoice to the re-invoice's
-- line (grn_carried_from / grn_moved_to). Keep this too: without it 33k units of received goods
-- read as 'not in GRN' on the re-invoices.
create or replace view warehouse.o2c_invoice_replacements as
with inc as (
  select cm.invoice_no,
         string_agg(distinct cm.credit_memo_no, ', ' order by cm.credit_memo_no) as inc_cm_nos
    from public.o2c_credit_memos cm
   where coalesce(cm.reason_code, '') = 'INC' and cm.invoice_no is not null
   group by cm.invoice_no
),
h as materialized (
  select h.invoice_no, h.invoice_date, h.customer_no, h.customer_name, h.ship_to_code,
         coalesce(cl.platform, h.platform) as platform,
         h.po_invoice_pattern, h.po_number, h.po_number_raw, k.po_key,
         case when h.cancelled then 'BC_CANCELLED' when inc.invoice_no is not null then 'INC_MEMO' end as cancellation_kind,
         coalesce(h.cancellation_cm_no, inc.inc_cm_nos) as cancellation_memo_no
    from public.o2c_invoice_hdr h
    cross join lateral (select upper(regexp_replace(coalesce(h.po_number_raw, ''), '[^A-Za-z0-9]', '', 'g')) as po_key) k
    left join inc on inc.invoice_no = h.invoice_no
    left join warehouse.channel_map_locations cl on cl.customer_no = h.customer_no and cl.ship_to_code = h.ship_to_code
),
c as materialized (
  -- a PO of at least 5 letters/digits with a digit in it: 'SERENITY SAMPLE' and the like are not POs
  select * from h where cancellation_kind is not null and length(po_key) >= 5 and po_key ~ '[0-9]'
),
live as materialized (
  select h.*, left(h.po_key, -1) as po_key_less1, left(h.po_key, -2) as po_key_less2
    from h where cancellation_kind is null
),
-- a later LIVE invoice of the same customer on the same PO: the same letters and digits, or the PO
-- plus the short suffix (A, -A, A1, -1) the ERP's duplicate-PO check forced on the re-invoice.
-- Three equality joins rather than one OR, so each is a hash join (one OR'd join took 12 s).
cand as (
  select c.invoice_no as c_inv, l.invoice_no as l_inv, l.invoice_date as l_date,
         case when l.po_key = c.po_key then 'SAME_PO' else 'PO_WITH_SUFFIX' end as link_rule,
         (c.po_invoice_pattern = 'ONE_PO_ONE_INVOICE') as one_po,
         (l.ship_to_code is not distinct from c.ship_to_code and l.invoice_date <= c.invoice_date + 3) as near_same_ship_to
    from c
    join (select l.invoice_no, l.invoice_date, l.customer_no, l.ship_to_code, l.po_key, l.po_number_raw, l.po_key as k from live l
          union all
          select l.invoice_no, l.invoice_date, l.customer_no, l.ship_to_code, l.po_key, l.po_number_raw, l.po_key_less1 from live l
           where right(l.po_key, 1) ~ '[A-Z0-9]'
          union all
          select l.invoice_no, l.invoice_date, l.customer_no, l.ship_to_code, l.po_key, l.po_number_raw, l.po_key_less2 from live l
           where right(l.po_key, 2) ~ '^[A-Z][0-9]$') l
      on l.customer_no = c.customer_no and l.k = c.po_key
   where (l.invoice_date, l.invoice_no) > (c.invoice_date, c.invoice_no)
     and l.invoice_date <= c.invoice_date + 90
     and (l.po_key = c.po_key
          -- a suffix must FOLLOW the PO as written (a letter, or a separator then a digit), never
          -- extend a number: 45485549561 is another PO, 4548554956-1 is this one again
          or l.po_number_raw ~ ('^' || regexp_replace(c.po_number, '([^A-Za-z0-9])', '\\\1', 'g')
                                || '([^A-Za-z0-9]*[A-Za-z][0-9]?|[^A-Za-z0-9]+[0-9])[^A-Za-z0-9]*$'))
),
sim as (
  select p.c_inv, p.l_inv,
         count(*) filter (where u.a_item is not null and u.b_item is not null) as items_common,
         sum(least(coalesce(u.a_qty, 0), coalesce(u.b_qty, 0)))
           / nullif(sum(greatest(coalesce(u.a_qty, 0), coalesce(u.b_qty, 0))), 0) as qty_similarity
    from cand p
    cross join lateral (
      select a.erp_item_no as a_item, a.invoiced_qty as a_qty, b.erp_item_no as b_item, b.invoiced_qty as b_qty
        from (select erp_item_no, invoiced_qty from public.o2c_invoice_lines where invoice_no = p.c_inv) a
        full join (select erp_item_no, invoiced_qty from public.o2c_invoice_lines where invoice_no = p.l_inv) b
          on b.erp_item_no = a.erp_item_no
    ) u
   group by p.c_inv, p.l_inv
),
best as (
  -- one PO, one invoice: the first later invoice on the PO is the re-invoice (it may bill a different
  -- item or quantity -- that is often why the first one was cancelled). Open-PO customers bill one PO
  -- every few days, so there it must go to the same ship-to within 3 days and carry >= 80% of the
  -- cancelled quantities; the closest match wins.
  select distinct on (p.c_inv) p.c_inv, p.l_inv, p.l_date, p.link_rule, s.items_common, s.qty_similarity
    from cand p
    left join sim s on s.c_inv = p.c_inv and s.l_inv = p.l_inv
   where p.one_po or (p.near_same_ship_to and s.qty_similarity >= 0.8)
   order by p.c_inv, case when p.one_po then 0 else -s.qty_similarity end, p.l_date, p.l_inv
)
select x.invoice_no as cancelled_invoice_no, x.invoice_date as cancelled_invoice_date,
       x.cancellation_kind, x.cancellation_memo_no,
       x.customer_no, x.customer_name, x.platform, x.ship_to_code, x.po_invoice_pattern,
       x.po_number, x.po_number_raw,
       ct.items as cancelled_items, ct.qty as cancelled_qty, ct.value as cancelled_value,
       case when b.l_inv is null then 'NOT_REINVOICED' else 'REINVOICED' end as status,
       b.l_inv as replacement_invoice_no, b.l_date as replacement_invoice_date,
       r.po_number_raw as replacement_po_number_raw,
       rt.items as replacement_items, rt.qty as replacement_qty, rt.value as replacement_value,
       b.l_date - x.invoice_date as days_to_replacement,
       b.link_rule, b.items_common, round(b.qty_similarity, 3) as qty_similarity,
       -- one step along a chain: the next cancelled invoice that went to the same replacement, else it
       case when b.l_inv is not null then
         coalesce(lead(x.invoice_no) over (partition by b.l_inv order by x.invoice_date, x.invoice_no), b.l_inv)
       end as next_invoice_no
  from h x
  left join best b on b.c_inv = x.invoice_no
  left join h r on r.invoice_no = b.l_inv
  left join lateral (select count(*) as items, sum(invoiced_qty) as qty, sum(invoiced_value) as value
                       from public.o2c_invoice_lines where invoice_no = x.invoice_no) ct on true
  left join lateral (select count(*) as items, sum(invoiced_qty) as qty, sum(invoiced_value) as value
                       from public.o2c_invoice_lines where invoice_no = b.l_inv) rt on b.l_inv is not null
 where x.cancellation_kind is not null;

comment on view warehouse.o2c_invoice_replacements is
  'One row per CANCELLED FY27 invoice (BC Cancel/Correct or an INC credit memo) and the LIVE invoice raised against the same PO in its place, if any. Migration 169.';

-- Birbal migrations 183 / 197 / 314 / 449 / 487 / 535: this is the live definition of 2026-12-03, as the database prints it,
-- plus 487 (2026-12-08): C00524 grn_date falls back to public.blinkit_portal_invoices (PartnersBiz portal export).
-- plus 535 (2026-12-17, ticket T-0015): a PO-level GRN (hot_grn, zepto_grn, flipkart_quick_grn: one received quantity per
-- PO x item, no invoice number) that left one invoice of the PO short and another in excess is shared oldest invoice first
-- (CTEs split_key .. carry_all, grn_match_method 'po+item+split'). As the database prints it on 2026-12-17.
-- plus 539 (2026-12-18): repeat invoices whose PO is written <PO>_001, _002 share the PO's GRN in that split; Blinkit's
-- split follows the portal (invoices the portal shows received in full first), a line that gets nothing stays GRN pending,
-- and a Blinkit line with no GRN on an invoice the portal shows received in full reads received (grn_match_method
-- 'portal_invoice_full'). As the database prints it on 2026-12-18.
-- 449 (owner: "DMG and FR is always Short GRN"): shgrn_cm_* and credit_status also count the memos whose reason
-- warehouse.return_reason_map folds into SHGRN. The matview above still takes raw SHGRN only. A Birbal migration
-- that changes this view must be copied here, or a rebuild of this file undoes it.
create or replace view warehouse.o2c_bridge as
 WITH inc AS (
         SELECT cm.invoice_no,
            string_agg(DISTINCT cm.credit_memo_no, ', '::text ORDER BY cm.credit_memo_no) AS inc_cm_nos
           FROM public.o2c_credit_memos cm
          WHERE ((COALESCE(cm.reason_code, ''::text) = 'INC'::text) AND (cm.invoice_no IS NOT NULL))
          GROUP BY cm.invoice_no
        ), rep AS MATERIALIZED (
         SELECT o2c_invoice_replacements.cancelled_invoice_no,
            o2c_invoice_replacements.cancelled_invoice_date,
            o2c_invoice_replacements.replacement_invoice_no,
            o2c_invoice_replacements.po_number
           FROM warehouse.o2c_invoice_replacements
          WHERE (o2c_invoice_replacements.replacement_invoice_no IS NOT NULL)
        ), rep_live AS (
         SELECT rep.replacement_invoice_no AS invoice_no,
            string_agg(rep.cancelled_invoice_no, ', '::text ORDER BY rep.cancelled_invoice_date, rep.cancelled_invoice_no) AS replaces_invoice_no,
            (array_agg(rep.po_number ORDER BY rep.cancelled_invoice_date, rep.cancelled_invoice_no))[1] AS original_po_number
           FROM rep
          GROUP BY rep.replacement_invoice_no
        ), moved AS MATERIALIZED (
         SELECT r.cancelled_invoice_no,
            r.replacement_invoice_no,
            cb.erp_item_no
           FROM ((rep r
             JOIN public.o2c_bridge cb ON (((cb.invoice_no = r.cancelled_invoice_no) AND (cb.grn_qty IS NOT NULL))))
             JOIN public.o2c_bridge rb ON (((rb.invoice_no = r.replacement_invoice_no) AND (rb.erp_item_no = cb.erp_item_no) AND (rb.grn_qty IS NULL))))
        ), carry AS (
         SELECT m.replacement_invoice_no AS invoice_no,
            m.erp_item_no,
            string_agg(DISTINCT m.cancelled_invoice_no, ', '::text) AS grn_carried_from,
            string_agg(DISTINCT cb.grn_feed, ', '::text) AS grn_feed,
            string_agg(DISTINCT cb.grn_nos, ', '::text) AS grn_nos,
            max(cb.grn_date) AS grn_date,
            sum(cb.grn_qty) AS grn_qty,
            sum(cb.grn_rejected_qty) AS grn_rejected_qty,
            string_agg(DISTINCT cb.grn_reject_reason, ', '::text) AS grn_reject_reason,
            (sum(cb.grn_duplicate_rows))::bigint AS grn_duplicate_rows,
            min(cb.grn_match_method) AS grn_match_method
           FROM (moved m
             JOIN public.o2c_bridge cb ON (((cb.invoice_no = m.cancelled_invoice_no) AND (cb.erp_item_no = m.erp_item_no))))
          GROUP BY m.replacement_invoice_no, m.erp_item_no
        ), nf AS MATERIALIZED (
         SELECT DISTINCT n.customer_no,
            regexp_replace(n.po_number, '_0[0-9][0-9]$'::text, ''::text) AS po_number,
            n.po_number AS po_raw,
            n.erp_item_no
           FROM public.o2c_bridge n
          WHERE ((n.grn_coverage = 'NOT_FOUND'::text) AND (n.grn_feed IS NULL) AND (n.invoice_status <> 'CANCELLED'::text) AND (COALESCE(n.invoiced_qty, (0)::numeric) > (0)::numeric) AND (n.po_number <> ''::text))
        ), bp AS MATERIALIZED (
         SELECT t.invoice_no,
            (p.pq / NULLIF(t.q, (0)::numeric)) AS ratio
           FROM (( SELECT o2c_bridge.invoice_no,
                    sum(o2c_bridge.invoiced_qty) AS q
                   FROM public.o2c_bridge
                  WHERE ((o2c_bridge.customer_no = 'C00524'::text) AND (o2c_bridge.invoice_status <> 'CANCELLED'::text))
                  GROUP BY o2c_bridge.invoice_no) t
             JOIN ( SELECT blinkit_portal_invoices.invoice_id,
                    sum(blinkit_portal_invoices.total_grn_quantity) AS pq
                   FROM public.blinkit_portal_invoices
                  WHERE (blinkit_portal_invoices.grn_date IS NOT NULL)
                  GROUP BY blinkit_portal_invoices.invoice_id) p ON ((p.invoice_id = t.invoice_no)))
        ), split_key AS MATERIALIZED (
         SELECT DISTINCT x.customer_no,
            regexp_replace(x.po_number, '_0[0-9][0-9]$'::text, ''::text) AS po_number,
            x.erp_item_no,
            x.grn_feed
           FROM public.o2c_bridge x
          WHERE ((x.po_number <> ''::text) AND (x.grn_feed = ANY (ARRAY['hot_grn'::text, 'zepto_grn'::text, 'flipkart_quick_grn'::text])) AND ((x.excess_qty > (0)::numeric) OR (EXISTS ( SELECT 1
                   FROM nf
                  WHERE ((nf.customer_no = x.customer_no) AND (nf.erp_item_no = x.erp_item_no) AND (nf.po_number = regexp_replace(x.po_number, '_0[0-9][0-9]$'::text, ''::text)))))))
        ), split_kp AS MATERIALIZED (
         SELECT k.customer_no,
            k.po_number,
            k.erp_item_no,
            k.grn_feed,
            k.po_number AS pn
           FROM split_key k
        UNION
         SELECT k.customer_no,
            k.po_number,
            k.erp_item_no,
            k.grn_feed,
            nf.po_raw AS pn
           FROM (split_key k
             JOIN nf ON (((nf.customer_no = k.customer_no) AND (nf.erp_item_no = k.erp_item_no) AND (nf.po_number = k.po_number) AND (nf.po_raw <> k.po_number))))
        ), split_base AS MATERIALIZED (
         SELECT sb.invoice_no,
            sb.erp_item_no,
            sb.customer_no,
            k.po_number,
            sb.invoice_date,
            COALESCE(sb.invoiced_qty, (0)::numeric) AS invoiced_qty,
            k.grn_feed,
            sb.grn_coverage,
            sb.grn_nos,
            COALESCE(sb.grn_date, sp.grn_date) AS grn_date,
            sb.grn_qty,
            sb.grn_rejected_qty,
            sb.grn_reject_reason,
            sb.grn_duplicate_rows,
            sb.grn_match_method,
            sb.short_qty,
            sb.excess_qty,
                CASE
                    WHEN (bp.ratio IS NOT NULL) THEN LEAST(bp.ratio, (1)::numeric)
                    ELSE NULL::numeric
                END AS portal_share
           FROM (((split_kp k
             CROSS JOIN LATERAL ( SELECT o_1.po_number,
                    o_1.po_number_raw,
                    o_1.po_suffixed,
                    o_1.platform,
                    o_1.customer_no,
                    o_1.customer_name,
                    o_1.customer_search_name,
                    o_1.po_invoice_pattern,
                    o_1.ship_to_code,
                    o_1.ship_to_name,
                    o_1.warehouse_code,
                    o_1.so_no,
                    o_1.invoice_no,
                    o_1.invoice_date,
                    o_1.invoice_status,
                    o_1.cancellation_cm_no,
                    o_1.replacement_invoice_no,
                    o_1.replaces_invoice_no,
                    o_1.erp_item_no,
                    o_1.item_name,
                    o_1.item_category,
                    o_1.po_qty,
                    o_1.invoiced_qty,
                    o_1.unit_price,
                    o_1.invoiced_value,
                    o_1.grn_feed,
                    o_1.grn_nos,
                    o_1.grn_date,
                    o_1.grn_qty,
                    o_1.grn_rejected_qty,
                    o_1.grn_reject_reason,
                    o_1.grn_duplicate_rows,
                    o_1.grn_match_method,
                    o_1.grn_coverage,
                    o_1.short_qty,
                    o_1.excess_qty,
                    o_1.short_value,
                    o_1.shgrn_cm_nos,
                    o_1.shgrn_cm_qty,
                    o_1.shgrn_cm_value,
                    o_1.credit_status
                   FROM public.o2c_bridge o_1
                  WHERE ((o_1.po_number = k.pn) AND (o_1.customer_no = k.customer_no) AND (o_1.erp_item_no = k.erp_item_no))
                 OFFSET 0) sb)
             LEFT JOIN public.blinkit_portal_invoices sp ON (((sp.invoice_id = sb.invoice_no) AND (sb.customer_no = 'C00524'::text))))
             LEFT JOIN bp ON ((bp.invoice_no = sb.invoice_no)))
          WHERE ((((sb.grn_feed = k.grn_feed) AND (sb.grn_coverage = ANY (ARRAY['ITEM_QTY'::text, 'ITEM_NOT_IN_GRN'::text]))) OR ((sb.grn_feed IS NULL) AND (sb.grn_coverage = 'NOT_FOUND'::text) AND (COALESCE(sb.invoiced_qty, (0)::numeric) > (0)::numeric) AND ((sb.customer_no <> 'C00524'::text) OR (bp.invoice_no IS NOT NULL)))) AND (sb.invoice_status <> 'CANCELLED'::text) AND (NOT (EXISTS ( SELECT 1
                   FROM inc i
                  WHERE (i.invoice_no = sb.invoice_no)))) AND (NOT (EXISTS ( SELECT 1
                   FROM moved m
                  WHERE ((m.replacement_invoice_no = sb.invoice_no) AND (m.erp_item_no = sb.erp_item_no))))))
        ), split_po AS (
         SELECT s.customer_no,
            s.po_number,
            s.erp_item_no,
            s.grn_feed,
            COALESCE(sum(s.grn_qty), (0)::numeric) AS pool,
            string_agg(DISTINCT s.grn_nos, ', '::text) AS pool_grn_nos,
            max(s.grn_date) AS pool_grn_date,
            bool_or((s.grn_coverage = 'NOT_FOUND'::text)) AS has_nf
           FROM split_base s
          GROUP BY s.customer_no, s.po_number, s.erp_item_no, s.grn_feed
         HAVING ((count(*) > 1) AND (NOT bool_or(((s.grn_qty IS NOT NULL) AND (s.grn_match_method ~~ 'invoice%'::text)))) AND (((sum(s.short_qty) > (0)::numeric) AND (sum(s.excess_qty) > (0)::numeric)) OR bool_or((s.grn_coverage = 'NOT_FOUND'::text))))
        ), split_run AS (
         SELECT s.invoice_no,
            s.erp_item_no,
            s.customer_no,
            s.po_number,
            s.invoice_date,
            s.invoiced_qty,
            s.grn_feed,
            s.grn_coverage,
            COALESCE(s.grn_nos, p.pool_grn_nos) AS grn_nos,
            COALESCE(s.grn_date, p.pool_grn_date) AS grn_date,
            s.grn_qty,
            s.grn_rejected_qty,
            s.grn_reject_reason,
            s.grn_duplicate_rows,
            s.grn_match_method,
            s.short_qty,
            s.excess_qty,
            s.portal_share,
            p.pool,
            p.has_nf,
            (sum(s.invoiced_qty) OVER (PARTITION BY s.customer_no, s.po_number, s.erp_item_no, s.grn_feed ORDER BY s.portal_share DESC NULLS LAST, s.invoice_date, s.invoice_no) - s.invoiced_qty) AS billed_before,
            sum(s.invoiced_qty) OVER (PARTITION BY s.customer_no, s.po_number, s.erp_item_no, s.grn_feed) AS billed_all,
            row_number() OVER (PARTITION BY s.customer_no, s.po_number, s.erp_item_no, s.grn_feed ORDER BY s.portal_share NULLS FIRST, s.invoice_date DESC, s.invoice_no DESC) AS from_last
           FROM (split_base s
             JOIN split_po p USING (customer_no, po_number, erp_item_no, grn_feed))
        ), carry_all AS MATERIALIZED (
         SELECT false AS pending,
            c.invoice_no,
            c.erp_item_no,
            c.grn_carried_from,
            c.grn_feed,
            c.grn_nos,
            c.grn_date,
            c.grn_qty,
            c.grn_rejected_qty,
            c.grn_reject_reason,
            c.grn_duplicate_rows,
            c.grn_match_method
           FROM carry c
        UNION ALL
         SELECT (((r.customer_no = 'C00524'::text) OR r.has_nf) AND (r.portal_share IS NULL) AND (r.invoiced_qty > (0)::numeric) AND ((GREATEST(LEAST(r.invoiced_qty, (r.pool - r.billed_before)), (0)::numeric) +
                CASE
                    WHEN (r.from_last = 1) THEN GREATEST((r.pool - r.billed_all), (0)::numeric)
                    ELSE (0)::numeric
                END) = (0)::numeric)) AS pending,
            r.invoice_no,
            r.erp_item_no,
            NULL::text AS grn_carried_from,
            r.grn_feed,
            r.grn_nos,
            r.grn_date,
            (GREATEST(LEAST(r.invoiced_qty, (r.pool - r.billed_before)), (0)::numeric) +
                CASE
                    WHEN (r.from_last = 1) THEN GREATEST((r.pool - r.billed_all), (0)::numeric)
                    ELSE (0)::numeric
                END) AS grn_qty,
            r.grn_rejected_qty,
            r.grn_reject_reason,
            r.grn_duplicate_rows,
            'po+item+split'::text AS grn_match_method
           FROM split_run r
          WHERE (NOT ((r.grn_coverage = 'NOT_FOUND'::text) AND (r.portal_share IS NULL) AND ((GREATEST(LEAST(r.invoiced_qty, (r.pool - r.billed_before)), (0)::numeric) +
                CASE
                    WHEN (r.from_last = 1) THEN GREATEST((r.pool - r.billed_all), (0)::numeric)
                    ELSE (0)::numeric
                END) = (0)::numeric)))
        ), xm AS MATERIALIZED (
         SELECT cm.invoice_no,
            cm.credit_memo_no
           FROM (public.o2c_credit_memos cm
             JOIN warehouse.return_reason_map rm ON (((rm.reason_code = cm.reason_code) AND (rm.normalized_code = 'SHGRN'::text))))
          WHERE ((cm.reason_code <> 'SHGRN'::text) AND (NOT cm.is_cancellation) AND (cm.invoice_no IS NOT NULL))
        ), xi AS (
         SELECT xm.invoice_no,
            string_agg(DISTINCT xm.credit_memo_no, ', '::text) AS cm_nos
           FROM xm
          GROUP BY xm.invoice_no
        ), xl AS (
         SELECT xm.invoice_no,
            COALESCE(rn.new_no, NULLIF(cl."Item_No", ''::text), cl."No") AS erp_item_no,
            string_agg(DISTINCT xm.credit_memo_no, ', '::text) AS cm_nos,
            sum(cl."Quantity") AS cm_qty,
            sum(cl."Line_Amount") AS cm_value
           FROM ((xm
             JOIN public.bc_posted_sales_cr_memo_lines cl ON (((cl."Document_No" = xm.credit_memo_no) AND (cl."Type" = 'Item'::text))))
             LEFT JOIN warehouse.item_rename_map rn ON ((rn.old_no = COALESCE(NULLIF(cl."Item_No", ''::text), cl."No"))))
          GROUP BY xm.invoice_no, COALESCE(rn.new_no, NULLIF(cl."Item_No", ''::text), cl."No")
        ), bridged AS (
         SELECT COALESCE(rl.original_po_number, b.po_number) AS po_number,
            b.po_number_raw,
            (b.po_suffixed OR COALESCE((rl.original_po_number <> b.po_number), false)) AS po_suffixed,
            COALESCE(l.platform, b.platform) AS platform,
            b.customer_no,
            b.customer_name,
            b.customer_search_name,
            b.po_invoice_pattern,
            b.ship_to_code,
            b.ship_to_name,
            b.warehouse_code,
            b.so_no,
            b.invoice_no,
            b.invoice_date,
                CASE
                    WHEN ((b.invoice_status = 'CANCELLED'::text) OR (inc.invoice_no IS NOT NULL)) THEN 'CANCELLED'::text
                    ELSE 'LIVE'::text
                END AS invoice_status,
            b.cancellation_cm_no,
            cr.replacement_invoice_no,
            rl.replaces_invoice_no,
            COALESCE(bic."No", b.erp_item_no) AS erp_item_no,
            COALESCE(bic."Description", b.item_name) AS item_name,
            b.item_category,
            b.po_qty,
            b.invoiced_qty,
            b.unit_price,
            b.invoiced_value,
                CASE
                    WHEN (cy.invoice_no IS NOT NULL) THEN cy.grn_feed
                    WHEN (mv.erp_item_no IS NOT NULL) THEN NULL::text
                    ELSE b.grn_feed
                END AS grn_feed,
                CASE
                    WHEN (cy.invoice_no IS NOT NULL) THEN cy.grn_nos
                    WHEN (mv.erp_item_no IS NOT NULL) THEN NULL::text
                    ELSE b.grn_nos
                END AS grn_nos,
                CASE
                    WHEN (cy.invoice_no IS NOT NULL) THEN cy.grn_date
                    WHEN (mv.erp_item_no IS NOT NULL) THEN NULL::date
                    ELSE COALESCE(b.grn_date, bpi.grn_date)
                END AS grn_date,
                CASE
                    WHEN ns.not_shipped THEN NULL::numeric
                    WHEN (cy.invoice_no IS NOT NULL) THEN cy.grn_qty
                    WHEN (mv.erp_item_no IS NOT NULL) THEN NULL::numeric
                    ELSE b.grn_qty
                END AS grn_qty,
                CASE
                    WHEN (cy.invoice_no IS NOT NULL) THEN cy.grn_rejected_qty
                    WHEN (mv.erp_item_no IS NOT NULL) THEN NULL::numeric
                    ELSE b.grn_rejected_qty
                END AS grn_rejected_qty,
                CASE
                    WHEN (cy.invoice_no IS NOT NULL) THEN cy.grn_reject_reason
                    WHEN (mv.erp_item_no IS NOT NULL) THEN NULL::text
                    ELSE b.grn_reject_reason
                END AS grn_reject_reason,
                CASE
                    WHEN (cy.invoice_no IS NOT NULL) THEN cy.grn_duplicate_rows
                    WHEN (mv.erp_item_no IS NOT NULL) THEN NULL::bigint
                    ELSE b.grn_duplicate_rows
                END AS grn_duplicate_rows,
                CASE
                    WHEN (cy.invoice_no IS NOT NULL) THEN cy.grn_match_method
                    WHEN (mv.erp_item_no IS NOT NULL) THEN NULL::text
                    ELSE b.grn_match_method
                END AS grn_match_method,
                CASE
                    WHEN (inc.invoice_no IS NOT NULL) THEN 'CANCELLED_INVOICE'::text
                    WHEN ns.not_shipped THEN 'NOT_SHIPPED'::text
                    WHEN (cy.invoice_no IS NOT NULL) THEN 'ITEM_QTY'::text
                    ELSE b.grn_coverage
                END AS grn_coverage,
                CASE
                    WHEN (inc.invoice_no IS NOT NULL) THEN NULL::numeric
                    WHEN ns.not_shipped THEN NULL::numeric
                    WHEN (cy.invoice_no IS NOT NULL) THEN GREATEST((b.invoiced_qty - cy.grn_qty), (0)::numeric)
                    ELSE b.short_qty
                END AS short_qty,
                CASE
                    WHEN (inc.invoice_no IS NOT NULL) THEN NULL::numeric
                    WHEN ns.not_shipped THEN NULL::numeric
                    WHEN (cy.invoice_no IS NOT NULL) THEN GREATEST((cy.grn_qty - b.invoiced_qty), (0)::numeric)
                    ELSE b.excess_qty
                END AS excess_qty,
                CASE
                    WHEN (inc.invoice_no IS NOT NULL) THEN NULL::numeric
                    WHEN ns.not_shipped THEN NULL::numeric
                    WHEN (cy.invoice_no IS NOT NULL) THEN round((GREATEST((b.invoiced_qty - cy.grn_qty), (0)::numeric) * COALESCE((b.invoiced_value / NULLIF(b.invoiced_qty, (0)::numeric)), (0)::numeric)), 2)
                    ELSE round((b.short_qty * COALESCE((b.invoiced_value / NULLIF(b.invoiced_qty, (0)::numeric)), (0)::numeric)), 2)
                END AS short_value,
            sc.cm_nos AS shgrn_cm_nos,
            sc.cm_qty AS shgrn_cm_qty,
            sc.cm_value AS shgrn_cm_value,
                CASE
                    WHEN (inc.invoice_no IS NOT NULL) THEN 'INVOICE_CANCELLED'::text
                    WHEN ns.not_shipped THEN 'NOT_SHIPPED'::text
                    WHEN (cy.invoice_no IS NOT NULL) THEN
                    CASE
                        WHEN (cy.grn_qty >= b.invoiced_qty) THEN
                        CASE
                            WHEN (sc.cm_qty > (0)::numeric) THEN 'CREDITED_WITHOUT_SHORTAGE'::text
                            ELSE 'GRN_FULL'::text
                        END
                        WHEN (COALESCE(sc.cm_qty, (0)::numeric) >= (b.invoiced_qty - cy.grn_qty)) THEN 'SHORT_CREDITED'::text
                        WHEN (COALESCE(sc.cm_qty, (0)::numeric) > (0)::numeric) THEN 'SHORT_PARTIALLY_CREDITED'::text
                        WHEN (sc.cm_nos IS NOT NULL) THEN 'SHORT_CREDITED_AT_INVOICE_LEVEL'::text
                        ELSE 'SHORT_CREDIT_PENDING'::text
                    END
                    WHEN ((xi.invoice_no IS NULL) OR (b.grn_coverage = 'CANCELLED_INVOICE'::text)) THEN b.credit_status
                    WHEN (b.grn_coverage = 'ITEM_QTY'::text) THEN
                    CASE
                        WHEN (b.grn_qty >= b.invoiced_qty) THEN
                        CASE
                            WHEN (sc.cm_qty > (0)::numeric) THEN 'CREDITED_WITHOUT_SHORTAGE'::text
                            ELSE 'GRN_FULL'::text
                        END
                        WHEN (COALESCE(sc.cm_qty, (0)::numeric) >= (b.invoiced_qty - b.grn_qty)) THEN 'SHORT_CREDITED'::text
                        WHEN (COALESCE(sc.cm_qty, (0)::numeric) > (0)::numeric) THEN 'SHORT_PARTIALLY_CREDITED'::text
                        ELSE 'SHORT_CREDITED_AT_INVOICE_LEVEL'::text
                    END
                    WHEN (b.grn_coverage = 'ITEM_NOT_IN_GRN'::text) THEN
                    CASE
                        WHEN (COALESCE(sc.cm_qty, (0)::numeric) >= b.invoiced_qty) THEN 'SHORT_CREDITED'::text
                        WHEN (COALESCE(sc.cm_qty, (0)::numeric) > (0)::numeric) THEN 'SHORT_PARTIALLY_CREDITED'::text
                        ELSE 'SHORT_CREDITED_AT_INVOICE_LEVEL'::text
                    END
                    ELSE 'CREDITED_NO_GRN_VISIBILITY'::text
                END AS credit_status,
                CASE
                    WHEN (b.invoice_status = 'CANCELLED'::text) THEN 'BC_CANCELLED'::text
                    WHEN (inc.invoice_no IS NOT NULL) THEN 'INC_MEMO'::text
                    ELSE NULL::text
                END AS cancellation_kind,
            COALESCE(b.cancellation_cm_no, inc.inc_cm_nos) AS cancellation_memo_no,
            cy.grn_carried_from,
            mv.replacement_invoice_no AS grn_moved_to,
            b.erp_item_no AS product_item_no
           FROM (((((((((((((public.o2c_bridge b
             LEFT JOIN public.blinkit_portal_invoices bpi ON (((bpi.invoice_id = b.invoice_no) AND (b.customer_no = 'C00524'::text))))
             LEFT JOIN warehouse.channel_map_locations l ON (((l.customer_no = b.customer_no) AND (l.ship_to_code = b.ship_to_code))))
             LEFT JOIN inc ON ((inc.invoice_no = b.invoice_no)))
             LEFT JOIN rep cr ON ((cr.cancelled_invoice_no = b.invoice_no)))
             LEFT JOIN rep_live rl ON ((rl.invoice_no = b.invoice_no)))
             LEFT JOIN carry_all cy ON (((cy.invoice_no = b.invoice_no) AND (cy.erp_item_no = b.erp_item_no))))
             LEFT JOIN moved mv ON (((mv.cancelled_invoice_no = b.invoice_no) AND (mv.erp_item_no = b.erp_item_no))))
             LEFT JOIN public.o2c_invoice_lines bil ON (((bil.invoice_no = b.invoice_no) AND (bil.erp_item_no = b.erp_item_no))))
             LEFT JOIN public.bc_item_card bic ON (((bic."No" = bil.erp_item_no_raw) AND (bil.erp_item_no_raw <> b.erp_item_no))))
             LEFT JOIN xi ON ((xi.invoice_no = b.invoice_no)))
             LEFT JOIN xl ON (((xl.invoice_no = b.invoice_no) AND (xl.erp_item_no = b.erp_item_no))))
             CROSS JOIN LATERAL ( SELECT
                        CASE
                            WHEN ((xl.invoice_no IS NOT NULL) AND (b.shgrn_cm_qty IS NOT NULL)) THEN concat_ws(', '::text, b.shgrn_cm_nos, xl.cm_nos)
                            WHEN (xl.invoice_no IS NOT NULL) THEN xl.cm_nos
                            WHEN (b.shgrn_cm_qty IS NOT NULL) THEN b.shgrn_cm_nos
                            ELSE NULLIF(concat_ws(', '::text, b.shgrn_cm_nos, xi.cm_nos), ''::text)
                        END AS cm_nos,
                        CASE
                            WHEN (xl.invoice_no IS NULL) THEN b.shgrn_cm_qty
                            ELSE (COALESCE(b.shgrn_cm_qty, (0)::numeric) + COALESCE(xl.cm_qty, (0)::numeric))
                        END AS cm_qty,
                        CASE
                            WHEN (xl.invoice_no IS NULL) THEN b.shgrn_cm_value
                            ELSE (COALESCE(b.shgrn_cm_value, (0)::numeric) + COALESCE(xl.cm_value, (0)::numeric))
                        END AS cm_value) sc)
             CROSS JOIN LATERAL ( SELECT ((inc.invoice_no IS NULL) AND (b.grn_coverage <> 'CANCELLED_INVOICE'::text) AND (COALESCE(b.invoiced_qty, (0)::numeric) = (0)::numeric) AND
                        CASE
                            WHEN (cy.invoice_no IS NULL) THEN (b.grn_qty IS NULL)
                            ELSE ((cy.grn_match_method = 'po+item+split'::text) AND (cy.grn_qty = (0)::numeric))
                        END AND (COALESCE(sc.cm_qty, (0)::numeric) = (0)::numeric)) AS not_shipped) ns)
        ), pf AS MATERIALIZED (
         SELECT bp.invoice_no
           FROM bp
          WHERE (bp.ratio >= (1)::numeric)
        )
 SELECT o.po_number,
    o.po_number_raw,
    o.po_suffixed,
    o.platform,
    o.customer_no,
    o.customer_name,
    o.customer_search_name,
    o.po_invoice_pattern,
    o.ship_to_code,
    o.ship_to_name,
    o.warehouse_code,
    o.so_no,
    o.invoice_no,
    o.invoice_date,
    o.invoice_status,
    o.cancellation_cm_no,
    o.replacement_invoice_no,
    o.replaces_invoice_no,
    o.erp_item_no,
    o.item_name,
    o.item_category,
    o.po_qty,
    o.invoiced_qty,
    o.unit_price,
    o.invoiced_value,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN NULL::text
            WHEN z.rb THEN COALESCE(o.grn_feed, 'hot_grn'::text)
            ELSE o.grn_feed
        END AS grn_feed,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN NULL::text
            ELSE o.grn_nos
        END AS grn_nos,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN NULL::date
            ELSE o.grn_date
        END AS grn_date,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN NULL::numeric
            WHEN z.rb THEN o.invoiced_qty
            ELSE o.grn_qty
        END AS grn_qty,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN NULL::numeric
            ELSE o.grn_rejected_qty
        END AS grn_rejected_qty,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN NULL::text
            ELSE o.grn_reject_reason
        END AS grn_reject_reason,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN NULL::bigint
            ELSE o.grn_duplicate_rows
        END AS grn_duplicate_rows,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN NULL::text
            WHEN z.rb THEN 'portal_invoice_full'::text
            ELSE o.grn_match_method
        END AS grn_match_method,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN 'NOT_FOUND'::text
            WHEN z.rb THEN 'ITEM_QTY'::text
            ELSE o.grn_coverage
        END AS grn_coverage,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN NULL::numeric
            WHEN z.rb THEN (0)::numeric
            ELSE o.short_qty
        END AS short_qty,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN NULL::numeric
            WHEN z.rb THEN COALESCE(o.excess_qty, (0)::numeric)
            ELSE o.excess_qty
        END AS excess_qty,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN NULL::numeric
            WHEN z.rb THEN (0)::numeric
            ELSE o.short_value
        END AS short_value,
    o.shgrn_cm_nos,
    o.shgrn_cm_qty,
    o.shgrn_cm_value,
        CASE
            WHEN (pc.invoice_no IS NOT NULL) THEN
            CASE
                WHEN (o.shgrn_cm_nos IS NOT NULL) THEN 'CREDITED_NO_GRN_VISIBILITY'::text
                ELSE 'GRN_NOT_AVAILABLE'::text
            END
            WHEN z.rb THEN
            CASE
                WHEN (o.shgrn_cm_qty > (0)::numeric) THEN 'CREDITED_WITHOUT_SHORTAGE'::text
                ELSE 'GRN_FULL'::text
            END
            ELSE o.credit_status
        END AS credit_status,
    o.cancellation_kind,
    o.cancellation_memo_no,
    o.grn_carried_from,
    o.grn_moved_to,
    o.product_item_no
   FROM (((bridged o
     LEFT JOIN pf ON ((pf.invoice_no = o.invoice_no)))
     LEFT JOIN carry_all pc ON ((pc.pending AND (pc.invoice_no = o.invoice_no) AND (pc.erp_item_no = o.product_item_no) AND (o.invoice_status = 'LIVE'::text))))
     CROSS JOIN LATERAL ( SELECT ((pf.invoice_no IS NOT NULL) AND (o.invoice_status = 'LIVE'::text) AND (COALESCE(o.invoiced_qty, (0)::numeric) > (0)::numeric) AND (o.grn_coverage = 'NOT_FOUND'::text) AND (pc.invoice_no IS NULL)) AS rb) z);

create or replace view warehouse.o2c_invoices as
select po_number,
       po_number_raw,
       po_suffixed,
       platform,
       customer_no,
       customer_name,
       customer_search_name,
       po_invoice_pattern,
       ship_to_code,
       ship_to_name,
       warehouse_code,
       so_no,
       invoice_no,
       invoice_date,
       invoice_status,
       cancellation_cm_no,
       replacement_invoice_no,
       replaces_invoice_no,
       count(*)                                                     as item_lines,
       sum(po_qty)                                                  as po_qty,
       sum(invoiced_qty)                                            as invoiced_qty,
       sum(invoiced_value)                                          as invoiced_value,
       max(grn_feed)                                                as grn_feed,
       max(grn_nos)                                                 as grn_nos,
       max(grn_date)                                                as grn_date,
       sum(grn_qty)                                                 as grn_qty,
       sum(short_qty)                                               as short_qty,
       sum(excess_qty)                                              as excess_qty,
       sum(short_value)                                             as short_value,
       count(*) filter (where grn_coverage = 'ITEM_NOT_IN_GRN')     as lines_not_in_grn,
       min(grn_coverage)                                            as grn_coverage,
       max(shgrn_cm_nos)                                            as shgrn_cm_nos,
       sum(shgrn_cm_qty)                                            as shgrn_cm_qty,
       sum(shgrn_cm_value)                                          as shgrn_cm_value,
       case when bool_or(invoice_status = 'CANCELLED') then 'INVOICE_CANCELLED'
            when bool_or(credit_status = 'SHORT_CREDIT_PENDING') then 'SHORT_CREDIT_PENDING'
            when bool_or(credit_status = 'NOT_IN_GRN_CREDIT_PENDING') then 'NOT_IN_GRN_CREDIT_PENDING'
            when bool_or(credit_status = 'SHORT_PARTIALLY_CREDITED') then 'SHORT_PARTIALLY_CREDITED'
            when bool_or(credit_status in ('SHORT_CREDITED', 'SHORT_CREDITED_AT_INVOICE_LEVEL')) then 'SHORT_CREDITED'
            when bool_or(credit_status = 'CREDITED_NO_GRN_VISIBILITY') then 'CREDITED_NO_GRN_VISIBILITY'
            when bool_and(credit_status in ('GRN_FULL', 'CREDITED_WITHOUT_SHORTAGE')) then 'GRN_FULL'
            when bool_or(credit_status = 'GRN_FULL') then 'PARTLY_VISIBLE_GRN_FULL'
            else 'GRN_NOT_AVAILABLE' end                            as credit_status,
       cancellation_kind,
       cancellation_memo_no,
       string_agg(distinct grn_carried_from, ', ')                  as grn_carried_from,
       string_agg(distinct grn_moved_to, ', ')                      as grn_moved_to
from warehouse.o2c_bridge
group by po_number, po_number_raw, po_suffixed, platform, customer_no, customer_name, customer_search_name,
         po_invoice_pattern, ship_to_code, ship_to_name, warehouse_code, so_no,
         invoice_no, invoice_date, invoice_status, cancellation_cm_no, replacement_invoice_no, replaces_invoice_no,
         cancellation_kind, cancellation_memo_no;

-- Birbal migration 033 (2026-09-09): a cancelled invoice must never be counted or listed
-- anywhere, so these two LIVE-only views are the surface Birbal actually queries; the
-- unfiltered ones above stay for cancellation/re-invoicing questions only. Recreate them
-- whenever the two views above are recreated, and keep the column list of those two
-- unchanged (create or replace will refuse a shape change while these depend on it).
create or replace view warehouse.o2c_bridge_live as
select * from warehouse.o2c_bridge where invoice_status = 'LIVE';
create or replace view warehouse.o2c_invoices_live as
select * from warehouse.o2c_invoices where invoice_status = 'LIVE';
create or replace view warehouse.o2c_credit_memos as select * from public.o2c_credit_memos;
create or replace view warehouse.o2c_grn_lines as
select g.feed, g.platform, g.po_number, g.invoice_ref_raw, g.invoice_no, g.match_method, g.grn_no, g.grn_date,
       g.feed_item_code, g.erp_item_no, g.received_qty, g.ordered_qty, g.rejected_qty, g.reject_reason, g.source_file,
       coalesce(mv.replacement_invoice_no, g.invoice_no) as effective_invoice_no
from public.o2c_grn_matched g
left join (
  select r.cancelled_invoice_no, r.replacement_invoice_no, cb.erp_item_no
    from warehouse.o2c_invoice_replacements r
    join public.o2c_bridge cb on cb.invoice_no = r.cancelled_invoice_no and cb.grn_qty is not null
    join public.o2c_bridge rb on rb.invoice_no = r.replacement_invoice_no and rb.erp_item_no = cb.erp_item_no and rb.grn_qty is null
) mv on mv.cancelled_invoice_no = g.invoice_no and mv.erp_item_no = g.erp_item_no;

create or replace view warehouse.ref_customer_invoicing as select * from public.ref_customer_invoicing;
create or replace view warehouse.zepto_grn as select * from public.zepto_grn;
create or replace view warehouse.amazon_grn as select * from public.amazon_grn;
grant select on warehouse.zepto_grn, warehouse.amazon_grn to birbal_scope_df78b2a571ce4041b7b1db77c72cb69e;
grant select on warehouse.o2c_invoice_replacements, warehouse.o2c_bridge, warehouse.o2c_invoices, warehouse.o2c_bridge_live, warehouse.o2c_invoices_live, warehouse.o2c_credit_memos, warehouse.o2c_grn_lines, warehouse.ref_customer_invoicing to birbal_scope_df78b2a571ce4041b7b1db77c72cb69e;
grant select on public.o2c_bridge, public.o2c_credit_memos, public.o2c_grn_matched, public.ref_customer_invoicing to birbal_scope_df78b2a571ce4041b7b1db77c72cb69e;
-- Supabase's default privileges hand every new object in public to anon/authenticated (the keys that ship in
-- browsers). Tables are protected by an empty RLS policy set; materialized views cannot have RLS, so the grant
-- must be revoked explicitly every time these are rebuilt.
revoke all on public.o2c_invoice_hdr, public.o2c_invoice_lines, public.o2c_grn_lines, public.o2c_grn_matched,
           public.o2c_credit_memos, public.o2c_bridge from anon, authenticated;
