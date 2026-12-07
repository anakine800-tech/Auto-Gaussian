"""Freeze the source of a standalone Gaussian checkpoint conversion."""
import json

INPUT = 'formchk-source.json'
SHA_PARAMETER = '--source-sha256'


def inputs(parent, attachment, params):
    if not params.get(SHA_PARAMETER):
        raise ValueError(f'FormChk requires --param={SHA_PARAMETER}=SHA256 from a verified checkpoint')
    source = dict(attachment, parent_bundle_sha256=parent['bundle_sha256'],
                  sha256=params[SHA_PARAMETER])
    data = (json.dumps(source, sort_keys=True, indent=2) + '\n').encode()
    preview = parent['science']
    science = {key: preview[key] for key in ('geometry', 'n_atoms', 'charge', 'multiplicity')}
    science.update(
        route='formchk parent.chk parent.fchk',
        stereochemistry_warning='Geometry and charge shown are from the frozen parent input. '
                                'FormChk exports the verified checkpoint without rerunning Gaussian.',
    )
    return science, data
