import functools


ACTIONS = {}


def cached(func):
    key = func.__name__

    @functools.wraps(func)
    def implementation(ctxt, **kwargs):
        if key not in ctxt._cache:
            ctxt._cache[key] = func(ctxt, **kwargs)
        return ctxt._cache[key]

    return implementation


def register_action(*, cache=False):
    def decorator(func):
        name = func.__name__.replace('_', '-')
        if name in ACTIONS:
            raise ValueError(f"Action {name!r} is already registered")

        @functools.wraps(func)
        def implementation(ctxt, **kwargs):
            with ctxt.logged(f"running {name} with arguments {kwargs}"):
                return func(ctxt, **kwargs)

        action = cached(implementation) if cache else implementation
        ACTIONS[name] = action
        return action

    return decorator
