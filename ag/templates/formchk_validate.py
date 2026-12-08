"""Check a FormChk result before publishing it from the PBS template."""
import math
import re
import sys


REQUIRED = {
    'Number of atoms': ('I', False),
    'Charge': ('I', False),
    'Multiplicity': ('I', False),
    'Atomic numbers': ('I', True),
    'Current cartesian coordinates': ('R', True),
    'SCF Energy': ('R', False),
    'Total Energy': ('R', False),
}


def integer(token):
    if not re.fullmatch(r'[+-]?[0-9]+', token):
        raise ValueError('expected an integer')
    return int(token)


def real(token):
    value = float(token.replace('D', 'E').replace('d', 'e'))
    if '_' in token or not math.isfinite(value):
        raise ValueError('expected a finite real number')
    return value


def read_array(rows, count, parse):
    remaining = count
    while remaining:
        tokens = next(rows, '').split()
        if not tokens or len(tokens) > remaining:
            raise ValueError('array length does not match its declaration')
        for token in tokens:
            parse(token)
        remaining -= len(tokens)


def validate(rows):
    rows = iter(rows)
    if not next(rows, '') or not next(rows, '').strip():
        raise ValueError('missing FCHK header')

    parsers = {'I': integer, 'R': real}
    fields = {}
    for line in rows:
        name = line[:40].strip()
        descriptor = line[40:].split()
        is_array = len(descriptor) == 3 and descriptor[1] == 'N='
        required = REQUIRED.get(name)
        if required:
            kind, expect_array = required
            if (len(descriptor) != (3 if expect_array else 2)
                    or descriptor[0] != kind or is_array != expect_array or name in fields):
                raise ValueError('invalid or repeated FCHK field ' + name)
        elif not is_array or descriptor[0] not in parsers:
            continue

        parse = parsers[descriptor[0]]
        try:
            if is_array:
                count = integer(descriptor[2])
                if count < 0:
                    raise ValueError('negative array length')
                read_array(rows, count, parse)
                if required:
                    fields[name] = count
            else:
                fields[name] = parse(descriptor[1])
        except ValueError as error:
            raise ValueError('invalid FCHK field {} ({})'.format(name, error)) from error

    missing = REQUIRED.keys() - fields.keys()
    if missing:
        raise ValueError('missing FCHK fields ' + ', '.join(sorted(missing)))
    atoms = fields['Number of atoms']
    if atoms < 1 or fields['Multiplicity'] < 1:
        raise ValueError('invalid FCHK atom count or multiplicity')
    if fields['Atomic numbers'] != atoms or fields['Current cartesian coordinates'] != 3 * atoms:
        raise ValueError('FCHK atom and coordinate counts disagree')


if __name__ == '__main__':
    try:
        with open(sys.argv[1], encoding='utf-8', errors='replace') as source:
            validate(source)
    except (OSError, ValueError) as error:
        sys.exit('FormChk output validation failed: {}'.format(error))
