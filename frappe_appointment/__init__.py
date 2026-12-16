__version__ = "1.3.4"

from frappe_appointment import monkey_patch

monkey_patch.patch_all()
