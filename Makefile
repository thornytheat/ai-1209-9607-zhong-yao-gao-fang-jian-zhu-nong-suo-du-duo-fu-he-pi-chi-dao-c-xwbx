.PHONY: test demo bench fault-replay trial-demo trial-bench serve

PYTHONPATH_ENV := PYTHONPATH=src

test:
	$(PYTHONPATH_ENV) python3 -m unittest discover -s tests -p "test_*.py" -v

demo:
	$(PYTHONPATH_ENV) python3 -m decoction_kettle_merge.cli demo

bench:
	$(PYTHONPATH_ENV) python3 -m decoction_kettle_merge.cli bench --items 800

fault-replay:
	$(PYTHONPATH_ENV) python3 -m decoction_kettle_merge.cli fault-replay

trial-demo:
	$(PYTHONPATH_ENV) python3 -m decoction_kettle_merge.cli trial-demo

trial-bench:
	$(PYTHONPATH_ENV) python3 -m decoction_kettle_merge.cli trial-bench --items 800

serve:
	$(PYTHONPATH_ENV) python3 -m decoction_kettle_merge.cli serve --host 0.0.0.0 --port 8000
