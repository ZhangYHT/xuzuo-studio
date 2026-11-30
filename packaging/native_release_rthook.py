"""Select the native desktop from inside the frozen production launcher."""

import sys


# An older launcher must retain its own default after an in-place rollback.
sys._xuzuo_native_release = True
