{
    'name': 'Augmont Security Hardening',
    'version': '18.0.1.0.0',
    'category': 'Hidden/Tools',
    'summary': 'Locks public self-signup and hides Python tracebacks from '
               'callers who are not logged-in internal users.',
    'description': """
Augmont Security Hardening
==========================
Fixes from the VAPT report of 20 Dec 2026 for erp.augmont.com.

Public self-signup is locked
----------------------------
* Nobody can create an account without an invitation: an uninvited
  sign-up is refused server-side, whatever the "Customer Account"
  setting says.
* The "Don't have an account?" link is hidden and /web/signup answers
  404 Not Found.
* On every install/upgrade the "Customer Account" setting (and each
  website's own setting, when Website is installed) is put back to
  "On invitation".
* Portal invitations ("Grant portal access"), password resets and
  internal-user invitations keep working.
""",
    'author': 'Anirath',
    'website': 'https://www.augmont.com/',
    'license': 'LGPL-3',
    'depends': ['auth_signup', 'web'],
    'data': [
        'data/enforce_invitation_only.xml',
    ],
    'installable': True,
    'application': False,
    'auto_install': False,
}
