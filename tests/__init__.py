import faulthandler
import os

# A run that stalls while tests are running prints where every thread is and stops, instead of hanging for ever. The suite takes about a
# minute on a quiet machine (and longer when several run side by side, as in tests/mutation_check.py), so the limit is generous: it is for a
# hang, not for a slow run. (A hang after the last test, during interpreter shutdown, is out of its reach; see docs/REFERENCE.md, known limits.)
faulthandler.dump_traceback_later(int(os.environ.get("TRANSFORMER_TEST_TIMEOUT", "300")), exit=True)
