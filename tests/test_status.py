import controller


def site(name, phase, ref):
    return {"metadata": {"name": name}, "status": {"phase": phase, "imageRef": ref}}


def test_rebuild_with_an_unchanged_image_is_already_served():
    served = [{"name": "a", "imageRef": "r@1"}, {"name": "b", "imageRef": "r@1"}]
    sites = [site("a", "Built", "r@1"), site("b", "Built", "r@2"), site("c", "Built", "r@1")]
    assert controller.already_served(sites, served) == [served[0]]


def test_only_built_sites_are_touched():
    served = [{"name": "a", "imageRef": "r@1"}]
    assert controller.already_served([site("a", "Ready", "r@1")], served) == []
