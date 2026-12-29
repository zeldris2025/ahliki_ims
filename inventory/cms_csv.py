"""CSV import / export for the CMS container register.

Import is two-step: parse() validates every row and reports problems without
touching the database, then apply() writes the valid rows. A container code that
is already sitting in a yard is updated rather than duplicated.
"""
import csv
import io
import re
from datetime import date, datetime

from django.db import transaction
from django.utils import timezone

from .forms import normalise_container_code
from .models import CmsContainer, ContainerReturn, PendingContainer, ShippingLine, Yard

# What the export writes: one row per container as it stands.
EXPORT_COLUMNS = ['Container Code', 'Description', 'Yard', 'Status', 'Owned', 'Vessel Voyage', 'A/Date', 'Driver',
                  'Note', 'Returned']
# The import template adds the transfer columns: fill Transfer To to move a container to another yard.
# The move is saved as a transfer, the same as the Transfer button, so it shows in the container's history.
COLUMNS = EXPORT_COLUMNS + ['Transfer To', 'Transfer Date']

SAMPLE_ROWS = [
    ['SWLU1234567', "40' dry — rice and flour", 'HQ-ALW-VAI', 'FULL', 'SWIRE', 'Southern Lily 2441N',
     '03/10/2026', 'Sione T.', 'Seal 448812', 'No', '', ''],
    ['PFLU7654321', "20' reefer", 'MATAUTU', 'EMPTY', 'PFL', 'Capitaine Quiros 112', '28/09/2026', '', '', 'No',
     'PALISI', '05/10/2026'],
]

# Normalised header → field. Headers are lower-cased with everything but letters/digits removed.
HEADER_ALIASES = {
    'containercode': 'code', 'container': 'code', 'code': 'code', 'containerno': 'code',
    'containernumber': 'code',
    'description': 'description', 'desc': 'description',
    'yard': 'yard',
    'status': 'status',
    'owned': 'owner', 'owner': 'owner', 'ownedby': 'owner', 'shipping': 'owner', 'shippingline': 'owner',
    'vesselvoyage': 'vessel_voyage', 'vessel': 'vessel_voyage', 'voyage': 'vessel_voyage',
    'adate': 'arrival_date', 'arrivaldate': 'arrival_date', 'arrival': 'arrival_date', 'date': 'arrival_date',
    'driver': 'driver', 'deliveredby': 'driver', 'truckdriver': 'driver',
    'note': 'note', 'notes': 'note',
    'returned': 'returned',
    'transferto': 'transfer_to', 'transfertoyard': 'transfer_to', 'transferyard': 'transfer_to',
    'moveto': 'transfer_to', 'toyard': 'transfer_to',
    'transferdate': 'transfer_date', 'transferreddate': 'transfer_date', 'movedate': 'transfer_date',
}
REQUIRED = ['code', 'yard', 'status', 'owner']
# On an update, a blank cell in one of these leaves the value already recorded.
OPTIONAL_FIELDS = {'description', 'vessel_voyage', 'arrival_date', 'note', 'driver'}

# Samoa writes dates day-first.
DATE_FORMATS = ['%Y-%m-%d', '%d/%m/%Y', '%d/%m/%y', '%d-%m-%Y', '%d-%m-%y', '%d.%m.%Y', '%d %b %Y',
                '%d-%b-%y', '%d-%b-%Y', '%d %B %Y', '%d/%m/%Y %H:%M', '%Y-%m-%d %H:%M:%S']
YES = {'yes', 'y', 'true', '1', 'returned'}
NO = {'no', 'n', 'false', '0', ''}

MAX_BYTES = 5 * 1024 * 1024


class ImportError_(Exception):
    """The file as a whole cannot be read (wrong type, no header, missing columns)."""


def _key(value):
    return re.sub(r'[^a-z0-9]', '', (value or '').lower())


def decode(raw_bytes):
    if len(raw_bytes) > MAX_BYTES:
        raise ImportError_('The file is larger than 5 MB — split it into smaller files.')
    for encoding in ('utf-8-sig', 'cp1252'):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ImportError_('Could not read the file — save it from Excel as "CSV UTF-8".')


def _parse_date(value, label='A/Date'):
    value = value.strip()
    if not value:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError(f'{label} "{value}" is not a date — use DD/MM/YYYY')


# Yard names as people write them on the weekly list → yard code.
YARD_ALIASES = {'hqvai': 'HQ-ALW-VAI', 'hq': 'HQ-ALW-VAI', 'hqalwvaitele': 'HQ-ALW-VAI',
                'notyetreleased': 'WHARF', 'notyetrelease': 'WHARF', 'wharf': 'WHARF'}


def _yard_finder():
    yards = {_key(y.code): y for y in Yard.objects.all()}

    def find(value):
        k = _key(value)
        if not k:
            return None
        if k in yards:
            return yards[k]
        if k in YARD_ALIASES:
            return yards.get(_key(YARD_ALIASES[k]))
        if k.endswith('yard') and k[:-4] in yards:          # "PALISI YARD"
            return yards[k[:-4]]
        # "MATAUTU-UTA" → MATAUTU, "NSW" → NSW-TARO-PACKING: one yard whose code starts the name, or the other way
        hits = [y for yk, y in yards.items() if k.startswith(yk) or yk.startswith(k)]
        return hits[0] if len(hits) == 1 else None
    return find


def _owner_finder():
    owners = {}
    for line in ShippingLine.objects.all():
        owners[_key(line.name)] = line
        # "BBE/MSA" also matches a cell that just says BBE or MSA.
        for part in re.split(r'[/,&]', line.name):
            owners.setdefault(_key(part), line)

    def find(value):
        for candidate in [value, re.sub(r'(?i)^\s*own(ed)?\s*(by)?\s*', '', value or '')] + \
                re.split(r'[/,&]', value or ''):
            line = owners.get(_key(candidate))
            if line:
                return line
        return None
    return find


def _read_template(table):
    """The import template: one header row, one container per row."""
    fields = [HEADER_ALIASES.get(_key(h)) for h in table[0]]
    missing = [f for f in REQUIRED if f not in fields]
    if missing:
        names = {'code': 'Container Code', 'yard': 'Yard', 'status': 'Status', 'owner': 'Owned'}
        raise ImportError_('Missing column(s): ' + ', '.join(names[m] for m in missing) +
                           '. Download the template to see the expected headers.')
    for line_no, cells in enumerate(table[1:], start=2):
        if not any(c.strip() for c in cells):
            continue
        raw = {}
        for field, cell in zip(fields, cells):
            if field and field not in raw:
                raw[field] = cell.strip()
        yield line_no, raw


def _is_weekly_list(table):
    """The weekly container list: a section per yard, each under a 'Containers … *Location*' header row."""
    return any(_key(r[1] if len(r) > 1 else '') == 'containers' and any(_key(c) == 'location' for c in r)
               for r in table[:20])


def _read_weekly_list(table):
    """The weekly container list (Full Container List Wk …). Each yard section has two header rows:
        ' ,HQ ALW VAITELE,,Shipping,Vessels,Vessel,,,,Start,End ,TRANSFER,RETURN,DRIVER'
        ' ,Containers,Descriptions,Owned,Voyage,A/DATE,,,*Location*,*Status*,*Status*,YARD,DATE'
    then one container per row. The cell after A/DATE is a working note (Need, MT, Transfer…).
    End status wins over Start status. TRANSFER YARD moves the box; the DATE beside it is the
    transfer date, or, with no transfer yard, the date it was returned to the wharf.
    The HQ section also has an 'EMPTIES RETURNED' block on the right: Container, Description, Owned,
    Voyage, A/Date, Location, Start, End, Transfer yard, Date, Driver. A row there that ends EMPTY
    (and is not being transferred) is marked returned."""
    left = right = None
    for i, cells in enumerate(table):
        cells = cells + [''] * 30
        keys = [_key(c) for c in cells]
        if keys[1] == 'containers' and 'location' in keys:
            statuses = [j for j, k in enumerate(keys) if k == 'status']
            above = [_key(c) for c in (table[i - 1] + [''] * 30)] if i else [''] * 30
            col = {'code': 1, 'description': keys.index('descriptions') if 'descriptions' in keys else 2,
                   'owner': keys.index('owned') if 'owned' in keys else 3,
                   'vessel_voyage': keys.index('voyage') if 'voyage' in keys else 4,
                   'arrival_date': keys.index('adate') if 'adate' in keys else 5,
                   'yard': keys.index('location'),
                   'start': statuses[0] if statuses else 9, 'end': statuses[1] if len(statuses) > 1 else 10}
            col['note'] = col['arrival_date'] + 1
            col['transfer_to'] = keys.index('yard') if 'yard' in keys else col['end'] + 1
            col['date'] = col['transfer_to'] + 1
            col['driver'] = above.index('driver') if 'driver' in above else col['date'] + 1
            left = col
            title = next((j for j, k in enumerate(above) if k.startswith('emptiesreturned')), None)
            right = None
            if title is not None:
                c = title - 1   # the container number sits one column left of the block's title
                right = dict(zip(['code', 'description', 'owner', 'vessel_voyage', 'arrival_date', 'yard', 'start',
                                  'end', 'transfer_to', 'date', 'driver'], range(c, c + 11)))
            continue
        if left is None or ('shipping' in keys and 'vessels' in keys):
            continue   # before the first section, or a yard's title row ("Palisi Yard, Shipping, Vessels…")
        for block, col in (('', left), (' (empties returned)', right)):
            if not col or not cells[col['code']].strip():
                continue
            raw = {f: cells[j].strip() for f, j in col.items()}
            if not re.search(r'\d', raw['code']) and not (raw['owner'] or raw['yard'] or raw['start'] or raw['end']):
                continue   # a side note beside the list ("PicNic Ham", "Friday"), not a container
            raw['status'] = raw.pop('end') or raw.pop('start')
            raw.pop('start', None)
            when = raw.pop('date')
            if raw['transfer_to']:
                raw['transfer_date'] = when
            elif when or (block and _key(raw['status']) == 'empty'):
                raw['returned'] = 'yes'
                raw['returned_date'] = when
            yield f'{i + 1}{block}', raw


def parse(text):
    """Return (rows, errors). rows: dicts ready for apply(); errors: (line, message).
    Reads the import template, or the weekly container list exactly as it is kept in Excel."""
    table = list(csv.reader(io.StringIO(text)))
    if not table:
        raise ImportError_('The file is empty.')
    source = _read_weekly_list(table) if _is_weekly_list(table) else _read_template(table)

    find_yard, find_owner = _yard_finder(), _owner_finder()
    statuses = {_key(label): value for value, label in CmsContainer.STATUS_CHOICES}
    active = {c.code: c for c in CmsContainer.objects.filter(returned=False).select_related('yard')}

    rows, errors, seen = [], [], {}
    for line_no, raw in source:
        problems = []

        code = normalise_container_code(raw.get('code', ''))
        if not code:
            problems.append('Container Code is blank')
        elif len(code) > 20:
            problems.append(f'Container Code "{code}" is longer than 20 characters')
        elif not re.search(r'\d', code):
            problems.append(f'"{code}" is not a container number')
        elif code in seen:
            problems.append(f'{code} is also on line {seen[code]}')

        yard = find_yard(raw.get('yard'))
        if not yard:
            problems.append(f'Yard "{raw.get("yard", "")}" is not one of the yards' if raw.get('yard')
                            else 'Yard is blank')
        status = statuses.get(_key(raw.get('status')))
        if not status:
            problems.append(f'Status "{raw.get("status", "")}" must be FULL, STORAGE or EMPTY')
        owner = find_owner(raw.get('owner'))
        if not owner:
            problems.append(f'Owned "{raw.get("owner", "")}" is not a shipping line — add it on the Shipping page first'
                            if raw.get('owner') else 'Owned is blank')
        arrival_raw = raw.get('arrival_date', '')
        try:
            # A cell with no digits ("OWN ALW", " ") is not a date: treat it as blank.
            arrival = _parse_date(arrival_raw if re.search(r'\d', arrival_raw) else '')
        except ValueError as e:
            arrival = None
            problems.append(str(e))
        returned_raw = raw.get('returned', '').strip().lower()
        if returned_raw not in YES | NO:
            problems.append(f'Returned "{raw.get("returned")}" must be Yes or No')
        try:
            returned_date = _parse_date(raw.get('returned_date', ''), 'Return date')
        except ValueError as e:
            returned_date = None
            problems.append(str(e))
        transfer_to = None
        if raw.get('transfer_to'):
            transfer_to = find_yard(raw['transfer_to'])
            if not transfer_to:
                problems.append(f'Transfer To "{raw["transfer_to"]}" is not one of the yards')
            elif returned_raw in YES:
                problems.append('A returned container cannot be transferred — clear Transfer To or Returned')
        try:
            transfer_date = _parse_date(raw.get('transfer_date', ''), 'Transfer Date')
        except ValueError as e:
            transfer_date = None
            problems.append(str(e))
        if transfer_date and not raw.get('transfer_to'):
            problems.append('Transfer Date is filled but Transfer To is blank')

        if problems:
            errors.append((line_no, '; '.join(problems)))
            continue
        seen[code] = line_no
        existing = active.get(code)
        if transfer_to and transfer_to.pk == yard.pk:
            transfer_to = None   # already going to that yard: nothing to move
        # Where the container will be after the import, and the move that gets it there (if any).
        from_yard = existing.yard if existing else yard
        to_yard = transfer_to or yard
        moves = to_yard.pk != from_yard.pk
        rows.append({
            'line': line_no,
            'code': code,
            'description': raw.get('description', '')[:255],
            'yard_id': yard.pk, 'yard': yard.code,
            'status': status,
            'owner_id': owner.pk, 'owner': owner.name,
            'vessel_voyage': raw.get('vessel_voyage', '')[:120],
            'arrival_date': arrival.isoformat() if arrival else '',
            'driver': raw.get('driver', '')[:120],
            'note': raw.get('note', ''),
            'returned': returned_raw in YES,
            'returned_date': returned_date.isoformat() if returned_date else '',
            'existing_id': existing.pk if existing else None,
            'transfer_from': from_yard.code if moves else '',
            'transfer_to_id': to_yard.pk if moves else None,
            'transfer_to': to_yard.code if moves else '',
            'transfer_date': transfer_date.isoformat() if transfer_date else '',
        })
    return rows, errors


@transaction.atomic
def apply(rows, user, request=None, filename=''):
    """Write parsed rows. Returns counts of created / updated / returned / skipped."""
    from . import cms_audit
    source = f'CSV import {filename}'.strip()
    counts = {'created': 0, 'updated': 0, 'transferred': 0, 'returned': 0, 'skipped': 0}
    for row in rows:
        values = {
            'description': row['description'], 'status': row['status'],
            'owner_id': row['owner_id'], 'vessel_voyage': row['vessel_voyage'],
            'arrival_date': row['arrival_date'] or None, 'note': row['note'],
            'driver': row.get('driver', ''),
        }
        container = CmsContainer.objects.filter(code=row['code'], returned=False).first()
        if container:
            before = cms_audit.snapshot(container)
            for k, v in values.items():
                if v in ('', None) and k in OPTIONAL_FIELDS:
                    continue   # a blank optional cell leaves what is already recorded
                setattr(container, k, v)
            # The yard only changes through a transfer below, so the move is recorded.
            container.save()
            counts['updated'] += 1
            changes = cms_audit.diff(before, cms_audit.snapshot(container))
            if changes:
                cms_audit.record(request, 'container_edited', f'{container.code} updated by CSV import',
                                 container, container.code, changes, source, user=user)
        elif row['returned'] and CmsContainer.objects.filter(
                code=row['code'], returned=True, arrival_date=values['arrival_date']).exists():
            counts['skipped'] += 1   # this visit is already in the returned history
            continue
        else:
            container = CmsContainer.objects.create(code=row['code'], created_by=user, yard_id=row['yard_id'],
                                                    **values)
            counts['created'] += 1
            cms_audit.record(request, 'container_added', f'{container.code} added to {container.yard} by CSV import',
                             container, container.code, source=source, user=user)
        to_yard_id = row.get('transfer_to_id')
        if to_yard_id and to_yard_id != container.yard_id:
            transfer(container, Yard.objects.get(pk=to_yard_id),
                     date.fromisoformat(row['transfer_date']) if row.get('transfer_date') else timezone.localdate(),
                     row.get('driver', ''), user.get_full_name() or user.get_username(), 'CSV import', user,
                     request=request, source=source)
            counts['transferred'] += 1
        if row['returned'] and not container.returned:
            mark_returned(container, date.fromisoformat(row['returned_date']) if row.get('returned_date') else None,
                          'CSV import', row.get('driver', ''), user, request=request, source=source)
            counts['returned'] += 1
    return counts


def mark_returned(container, returned_date, staff_name, driver, user, request=None, source=''):
    from . import cms_audit
    ContainerReturn.objects.create(
        container=container, description=container.description, yard=container.yard,
        status=container.status, returned_date=returned_date, staff_name=staff_name, driver=driver,
        recorded_by=user)
    container.returned = True
    container.save(update_fields=['returned', 'updated_at'])
    details = {'Returned date': returned_date.strftime('%d/%m/%Y') if returned_date else '',
               'Yard': str(container.yard), 'Staff': staff_name, 'Driver': driver}
    cms_audit.record(request, 'returned', f'{container.code} returned to the wharf from {container.yard}',
                     container, container.code, {k: ['', v] for k, v in details.items() if v}, source, user=user)


def write_containers(response, containers):
    writer = csv.writer(response)
    writer.writerow(EXPORT_COLUMNS + ['Return Due', 'Days Left'])
    for c in containers:
        writer.writerow([
            c.code, c.description, c.yard.code, c.get_status_display().upper(), c.owner.name, c.vessel_voyage,
            c.arrival_date.strftime('%d/%m/%Y') if c.arrival_date else '', c.driver, c.note,
            'Yes' if c.returned else 'No',
            c.return_due.strftime('%d/%m/%Y') if c.return_due else '',
            '' if c.days_left is None else c.days_left,
        ])


def write_returns(response, returns):
    writer = csv.writer(response)
    writer.writerow(['Container', 'Description', 'Yard', 'Status', 'Location', 'Returned Date', 'Staff Name',
                     'Driver'])
    for r in returns:
        writer.writerow([
            r.container.code, r.description, r.yard.code if r.yard else '', r.get_status_display().upper(),
            r.location, r.returned_date.strftime('%d/%m/%Y') if r.returned_date else '', r.staff_name, r.driver,
        ])


def transfer(container, to_yard, transferred_date, driver, staff_name, note, user, request=None, source=''):
    """Move a container to another yard and keep a record of the move."""
    from . import cms_audit
    from .models import ContainerTransfer
    from_yard = container.yard
    ContainerTransfer.objects.create(
        container=container, from_yard=container.yard, to_yard=to_yard, transferred_date=transferred_date,
        driver=driver, staff_name=staff_name, note=note, recorded_by=user)
    container.yard = to_yard
    container.save()   # save() so a transfer to the wharf adds the NOT YET RELEASED note
    changes = {'Yard': [str(from_yard), str(to_yard)], 'Date': ['', transferred_date.strftime('%d/%m/%Y')]}
    changes.update({k: ['', v] for k, v in (('Driver', driver), ('Staff', staff_name), ('Reason', note)) if v})
    cms_audit.record(request, 'transferred', f'{container.code} transferred from {from_yard} to {to_yard}',
                     container, container.code, changes, source, user=user)


# ── Pending list ─────────────────────────────────────────────────────────────

PENDING_COLUMNS = ['Container Code', 'Description', 'Owned', 'Vessel Voyage', 'ETA', 'Note']
PENDING_SAMPLE_ROWS = [
    ['SWLU1234567', "1x40'FCL rice and flour", 'SWIRE', 'Southern Lily 2441N', '03/10/2026', ''],
    ['PFLU7654321', "1x20'FCL reefer", 'PFL', 'Capitaine Quiros 112', '', 'ETA to be confirmed'],
]
PENDING_ALIASES = {
    **{k: v for k, v in HEADER_ALIASES.items() if v in ('code', 'description', 'owner', 'vessel_voyage', 'note')},
    **{k: 'eta' for k, v in HEADER_ALIASES.items() if v == 'arrival_date'},
    'containers': 'code', 'containernumbers': 'code', 'descriptions': 'description',
    'eta': 'eta', 'etadate': 'eta', 'expectedarrival': 'eta', 'expecteddate': 'eta', 'arrivingon': 'eta',
}
HEADER_SEARCH_ROWS = 10   # the header may sit under a title


def parse_pending(text):
    """Return (rows, errors) for the pending list. Only the container code is required."""
    table = list(csv.reader(io.StringIO(text)))
    if not table:
        raise ImportError_('The file is empty.')
    if _is_weekly_list(table):
        raise ImportError_('This is the weekly container list, which is for containers already in the yards. '
                           'Import it from the Containers page.')
    head = next((i for i, cells in enumerate(table[:HEADER_SEARCH_ROWS])
                 if 'code' in [PENDING_ALIASES.get(_key(c)) for c in cells]), None)
    if head is None:
        raise ImportError_('Missing column: Container Code. Download the template to see the expected headers.')
    fields = [PENDING_ALIASES.get(_key(h)) for h in table[head]]

    find_owner = _owner_finder()
    in_yard = {c.code: c.yard.code for c in CmsContainer.objects.filter(returned=False).select_related('yard')}
    pending = set(PendingContainer.objects.values_list('code', flat=True))
    rows, errors, seen = [], [], {}
    for line_no, cells in enumerate(table[head + 1:], start=head + 2):
        if not any(c.strip() for c in cells):
            continue
        raw = {}
        for field, cell in zip(fields, cells):
            if field and field not in raw:
                raw[field] = cell.strip()
        problems = []
        code = normalise_container_code(raw.get('code', ''))
        if not code:
            problems.append('Container Code is blank')
        elif len(code) > 20:
            problems.append(f'Container Code "{code}" is longer than 20 characters')
        elif not re.search(r'\d', code):
            problems.append(f'"{code}" is not a container number')
        elif code in seen:
            problems.append(f'{code} is also on line {seen[code]}')
        elif code in in_yard:
            problems.append(f'{code} is already in the container list, in {in_yard[code]}')
        owner = find_owner(raw['owner']) if raw.get('owner') else None
        if raw.get('owner') and not owner:
            problems.append(f'Owned "{raw["owner"]}" is not a shipping line — add it on the Shipping page first')
        eta_raw, eta = raw.get('eta', ''), None
        try:
            # A cell with no digits ("TBC") is not a date: treat it as blank.
            eta = _parse_date(eta_raw if re.search(r'\d', eta_raw) else '', 'ETA')
        except ValueError as e:
            problems.append(str(e))
        if problems:
            errors.append((line_no, '; '.join(problems)))
            continue
        seen[code] = line_no
        rows.append({
            'line': line_no, 'code': code, 'exists': code in pending,
            'description': raw.get('description', '')[:255], 'owner': owner,
            'vessel_voyage': raw.get('vessel_voyage', '')[:120], 'eta': eta, 'note': raw.get('note', ''),
        })
    return rows, errors


@transaction.atomic
def apply_pending(rows, user, request=None, filename=''):
    """Write rows from parse_pending(). A code already pending is updated; blank cells keep what is recorded."""
    from . import cms_audit
    source = f'CSV import {filename}'.strip()
    counts = {'created': 0, 'updated': 0}
    for row in rows:
        values = {k: row[k] for k in ('description', 'owner', 'vessel_voyage', 'eta', 'note') if row[k]}
        item = PendingContainer.objects.filter(code=row['code']).first()
        if item is None:
            item = PendingContainer.objects.create(code=row['code'], created_by=user, **values)
            counts['created'] += 1
            cms_audit.record(request, 'pending_added', f'{item.code} added to the pending list by CSV import',
                             item, item.code, source=source, user=user)
            continue
        before = cms_audit.snapshot(item, cms_audit.PENDING_FIELDS)
        for k, v in values.items():
            setattr(item, k, v)
        item.save()
        counts['updated'] += 1
        changes = cms_audit.diff(before, cms_audit.snapshot(item, cms_audit.PENDING_FIELDS))
        if changes:
            cms_audit.record(request, 'pending_edited', f'{item.code} updated on the pending list by CSV import',
                             item, item.code, changes, source, user=user)
    return counts


# ── Returned list ────────────────────────────────────────────────────────────

RETURN_COLUMNS = ['Container Code', 'Description', 'Yard', 'Status', 'Owned', 'Vessel Voyage', 'A/Date',
                  'Delivery Driver', 'Returned Date', 'Return Driver', 'Staff Name', 'Note']
RETURN_SAMPLE_ROWS = [
    ['SWLU1234567', "40' dry — rice and flour", 'HQ-ALW-VAI', 'EMPTY', 'SWIRE', 'Southern Lily 2441N', '03/10/2026',
     'Sione T.', '05/11/2026', 'Example Driver', 'Example Staff', ''],
    ['PFLU7654321', '', '', '', '', '', '', '', '06/11/2026', 'Example Driver', '', 'Already in a yard: code and date are enough'],
]
RETURN_ALIASES = {
    **{k: v for k, v in HEADER_ALIASES.items()
       if v in ('code', 'description', 'yard', 'status', 'owner', 'vessel_voyage', 'arrival_date', 'note') and k != 'date'},
    'containers': 'code', 'containernumbers': 'code', 'descriptions': 'description', 'location': 'location',
    'deliverydriver': 'driver', 'deliveredby': 'driver', 'arrivaldriver': 'driver',
    'returneddate': 'returned_date', 'returndate': 'returned_date', 'datereturned': 'returned_date',
    'returnedon': 'returned_date',
    # On a list of returns, a plain "Driver" is the one who took the container back (as in this page's export).
    'driver': 'return_driver', 'returndriver': 'return_driver', 'returneddriver': 'return_driver',
    'returnedby': 'return_driver', 'staffname': 'staff_name', 'staff': 'staff_name',
}


def parse_returns(text):
    """Return (rows, errors) for a list of returned containers. Every row needs a code and a returned date.
    Each row's 'kind' says what the import does with it:
        yard     the container is in a yard now: it is marked returned
        history  it is not in a yard (or the return is from before its current visit): added as returned
        undated  the return is already recorded without a date: the date is filled in
        skip     this return is already recorded"""
    table = list(csv.reader(io.StringIO(text)))
    if not table:
        raise ImportError_('The file is empty.')
    head = next((i for i, cells in enumerate(table[:HEADER_SEARCH_ROWS])
                 if 'code' in [RETURN_ALIASES.get(_key(c)) for c in cells]), None)
    fields = [RETURN_ALIASES.get(_key(h)) for h in table[head]] if head is not None else []
    missing = [name for f, name in (('code', 'Container Code'), ('returned_date', 'Returned Date')) if f not in fields]
    if missing:
        raise ImportError_('Missing column(s): ' + ', '.join(missing) +
                           '. Download the template to see the expected headers.')
    if 'yard' not in fields:   # with a Yard column, Location is where it went (the wharf), as in the export
        fields = ['yard' if f == 'location' else f for f in fields]

    find_yard, find_owner = _yard_finder(), _owner_finder()
    statuses = {_key(label): value for value, label in CmsContainer.STATUS_CHOICES}
    active = {c.code: c for c in CmsContainer.objects.filter(returned=False).select_related('yard', 'owner')}
    recorded = {}
    for r in ContainerReturn.objects.select_related('container', 'yard', 'container__owner'):
        recorded.setdefault(r.container.code, []).append(r)
    today = timezone.localdate()

    rows, errors, seen, claimed = [], [], {}, {}
    for line_no, cells in enumerate(table[head + 1:], start=head + 2):
        if not any(c.strip() for c in cells):
            continue
        raw = {}
        for field, cell in zip(fields, cells):
            # With two Status columns (start and end), the last one filled is the status it was returned with.
            if field and (field not in raw or (field == 'status' and cell.strip())):
                raw[field] = cell.strip()
        problems = []

        code = normalise_container_code(raw.get('code', ''))
        if not code:
            problems.append('Container Code is blank')
        elif len(code) > 20:
            problems.append(f'Container Code "{code}" is longer than 20 characters')
        elif not re.search(r'\d', code):
            problems.append(f'"{code}" is not a container number')

        dates = {}
        for field, label in (('returned_date', 'Returned Date'), ('arrival_date', 'A/Date')):
            try:
                dates[field] = _parse_date(raw.get(field, ''), label)
            except ValueError as e:
                dates[field] = None
                problems.append(str(e))
        returned_date, arrival = dates['returned_date'], dates['arrival_date']
        if not raw.get('returned_date'):
            problems.append('Returned Date is blank')
        if returned_date and returned_date > today:
            problems.append(f'Returned Date {returned_date:%d/%m/%Y} is in the future')
        if returned_date and arrival and returned_date < arrival:
            problems.append(f'Returned Date {returned_date:%d/%m/%Y} is before the A/Date {arrival:%d/%m/%Y}')
        if code and returned_date and (code, returned_date) in seen:
            problems.append(f'{code} returned on {returned_date:%d/%m/%Y} is also on line {seen[code, returned_date]}')

        yard = find_yard(raw.get('yard'))
        if raw.get('yard') and not yard:
            problems.append(f'Yard "{raw["yard"]}" is not one of the yards')
        status = statuses.get(_key(raw.get('status')))
        if raw.get('status') and not status:
            problems.append(f'Status "{raw["status"]}" must be FULL, STORAGE or EMPTY')
        owner = find_owner(raw['owner']) if raw.get('owner') else None
        if raw.get('owner') and not owner:
            problems.append(f'Owned "{raw["owner"]}" is not a shipping line — add it on the Shipping page first')

        kind, target = 'history', None
        if not problems:
            past = recorded.get(code, [])
            current = active.get(code)
            if current and current.arrival_date and returned_date < current.arrival_date:
                current = None   # a return from before its current visit
            same_visit = next((r for r in past if arrival and r.container.arrival_date == arrival), None)
            undated = [r for r in past if not r.returned_date
                       and (not arrival or not r.container.arrival_date or r.container.arrival_date == arrival)]
            if any(r.returned_date == returned_date for r in past):
                kind = 'skip'
            elif same_visit and same_visit.returned_date:
                problems.append(f'{code} that arrived {arrival:%d/%m/%Y} is already recorded as returned on '
                                f'{same_visit.returned_date:%d/%m/%Y}')
            elif same_visit:
                kind, target = 'undated', same_visit
            elif current:
                kind, target = 'yard', current
                if code in claimed:
                    problems.append(f'{code} is also on line {claimed[code]}, and it is only in a yard once')
                if yard and yard.pk != current.yard_id:
                    problems.append(f'{code} is in {current.yard.code}, not {yard.code}. Transfer it first, or leave Yard blank')
                if arrival and current.arrival_date and arrival != current.arrival_date:
                    problems.append(f'{code} has A/Date {current.arrival_date:%d/%m/%Y} in the system, not '
                                    f'{arrival:%d/%m/%Y}. Correct it, or leave A/Date blank')
            elif len(undated) == 1 and code not in claimed:
                kind, target = 'undated', undated[0]
            else:
                blank = [name for name, v in (('Yard', yard), ('Status', status), ('Owned', owner)) if not v]
                if blank:
                    problems.append(f'{code} is not in a yard now, so fill in {", ".join(blank)} to add it to the returned list')
        if problems:
            errors.append((line_no, '; '.join(problems)))
            continue
        seen[code, returned_date] = line_no
        if target is not None:
            claimed[code] = line_no

        box = target.container if kind == 'undated' else target
        rows.append({
            'line': line_no, 'kind': kind, 'target': target, 'code': code, 'returned_date': returned_date,
            'return_driver': raw.get('return_driver', '')[:120], 'staff_name': raw.get('staff_name', '')[:120],
            # What the file says; blank cells keep what is recorded.
            'values': {k: v for k, v in {
                'description': raw.get('description', '')[:255], 'status': status, 'owner': owner,
                'vessel_voyage': raw.get('vessel_voyage', '')[:120], 'arrival_date': arrival,
                'driver': raw.get('driver', '')[:120], 'note': raw.get('note', '')}.items() if v},
            # For the preview: the file's value, or the recorded one.
            'yard': (target.yard if target is not None else None) or yard,
            'description': raw.get('description') or (box.description if box else ''),
            'status': status or (target.status if target is not None else ''),
            'owner': owner or (box.owner if box else None),
            'arrival_date': arrival or (box.arrival_date if box else None),
            'yard_to_save': yard,
        })
    return rows, errors


@transaction.atomic
def apply_returns(rows, user, request=None, filename=''):
    """Write rows from parse_returns(). A blank Staff Name is saved as the person importing."""
    from . import cms_audit
    source = f'CSV import {filename}'.strip()
    counts = {'returned': 0, 'added': 0, 'dated': 0, 'skipped': 0}
    for row in rows:
        kind, values = row['kind'], row['values']
        if kind == 'skip':
            counts['skipped'] += 1
            continue
        if kind == 'undated':
            record = row['target']
            before = {'Driver': record.driver, 'Staff': record.staff_name}
            record.returned_date = row['returned_date']
            record.driver = row['return_driver'] or record.driver
            record.staff_name = row['staff_name'] or record.staff_name
            record.save(update_fields=['returned_date', 'driver', 'staff_name'])
            changes = {'Returned date': ['', f"{row['returned_date']:%d/%m/%Y}"],
                       **cms_audit.diff(before, {'Driver': record.driver, 'Staff': record.staff_name})}
            cms_audit.record(request, 'container_edited', f"{row['code']}: returned date filled in by CSV import",
                             record.container, row['code'], changes, source, user=user)
            counts['dated'] += 1
            continue
        if kind == 'yard':
            container = row['target']
            before = cms_audit.snapshot(container)
            for k, v in values.items():
                setattr(container, k, v)
            changes = cms_audit.diff(before, cms_audit.snapshot(container))
            if changes:
                container.save()
                cms_audit.record(request, 'container_edited', f'{container.code} updated by CSV import',
                                 container, container.code, changes, source, user=user)
            counts['returned'] += 1
        else:
            # Created as returned: the same code may be in a yard on a later visit.
            container = CmsContainer.objects.create(code=row['code'], yard=row['yard_to_save'], returned=True,
                                                    created_by=user, **values)
            cms_audit.record(request, 'container_added', f'{container.code} added as returned by CSV import',
                             container, container.code, source=source, user=user)
            counts['added'] += 1
        mark_returned(container, row['returned_date'], row['staff_name'] or user.get_full_name() or user.get_username(),
                      row['return_driver'], user, request=request, source=source)
    return counts


@transaction.atomic
def devan(pending, yard, arrival_date, user, request=None):
    """Move a pending container into the container list as a full container in `yard`."""
    from . import cms_audit
    container = CmsContainer.objects.create(
        code=pending.code, description=pending.description, yard=yard, status=CmsContainer.STATUS_FULL,
        owner=pending.owner, vessel_voyage=pending.vessel_voyage, arrival_date=arrival_date, note=pending.note,
        created_by=user)
    cms_audit.record(request, 'devanned', f'{container.code} devanned: moved from Pending to {yard}', container,
                     container.code, {k: ['', v] for k, v in cms_audit.snapshot(container).items()
                                      if v and k != 'Returned'}, 'Pending', user=user)
    pending.delete()
    return container
