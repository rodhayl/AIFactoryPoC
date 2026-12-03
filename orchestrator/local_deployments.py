"""Historical installation-specific targets remain blocked in the distribution."""


def ready(cfg, db, job, target):
    return False, "La receta de esta instalación no está disponible."
