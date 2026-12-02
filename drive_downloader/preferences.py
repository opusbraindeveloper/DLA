"""Small explicit local preferences, independent of current transfer intent."""
import json
import os

from .storage import SafeRoot
from .errors import AppError

MAX_TRANSFERS = 8
TRANSFER_LIMITS = {'global': MAX_TRANSFERS, 'google-drive': 6, 'github-release': 4,
                   'media': 2, 'http': MAX_TRANSFERS, 'http_host': 4}
DEFAULTS = dict(default_destination='', default_concurrency=4, reduced_motion=False, locale='en',
                transfer_limits=TRANSFER_LIMITS)


class Preferences:
    def preferences(self):
        values = dict(DEFAULTS, transfer_limits=dict(TRANSFER_LIMITS))
        for row in self.db.rows('SELECT key,value FROM preferences'):
            if row['key'] in values:
                values[row['key']] = json.loads(row['value'])
        return values

    def save_preferences(self, changes):
        if not isinstance(changes, dict) or any(key not in DEFAULTS for key in changes):
            raise AppError('preferences_invalid')
        values = dict(changes)
        if 'locale' in values and (not isinstance(values['locale'], str) or values['locale'] not in ('es', 'en')):
            raise AppError('locale_invalid')
        if 'default_concurrency' in values:
            count = values['default_concurrency']
            if type(count) is not int or not 1 <= count <= 8:
                raise AppError('concurrency_invalid')
        if 'reduced_motion' in values and type(values['reduced_motion']) is not bool:
            raise AppError('motion_invalid')
        if 'transfer_limits' in values:
            limits = values['transfer_limits']
            if (not isinstance(limits, dict) or limits.keys() != TRANSFER_LIMITS.keys()
                    or any(type(value) is not int or not 1 <= value <= MAX_TRANSFERS for value in limits.values())):
                raise AppError('transfer_limits_invalid')
        if 'default_destination' in values:
            destination = values['default_destination']
            if not isinstance(destination, str) or len(destination) > 4096 or '\x00' in destination:
                raise AppError('destination_invalid')
            if destination:
                destination = os.path.expanduser(destination)
                if not os.path.isabs(destination):
                    raise AppError('destination_absolute')
                destination = os.path.abspath(destination)
                try:
                    with SafeRoot(destination):
                        pass
                except OSError:
                    raise AppError('destination_unavailable') from None
            values['default_destination'] = destination
        with self.guard, self.db.transaction() as connection:
            for key, value in values.items():
                connection.execute('INSERT INTO preferences(key,value) VALUES(?,?) '
                                   'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                   (key, json.dumps(value)))
        if 'transfer_limits' in values:
            self.wake.set()
        return self.preferences()
