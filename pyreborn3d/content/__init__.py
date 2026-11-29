"""Content loaders for the 3D client (shapes, images). Imported by the renderer only; uses numpy.

Everything here reads files a server chose, so every loader is bounded and reports failure by
returning None (counted), never by raising into the frame loop.
"""
