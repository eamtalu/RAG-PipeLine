"""Turning one queued byte range into stored rows, by the kind of log it came from.

The SSH fetcher and the queue (`log_source_objects`) do not care what a file contains. This
package is where the kind matters: `ingestors.ingestor_for(log_format)` gives the parse worker the
object that knows how to read one kind and where its rows go. A new kind of log is one ingestor
registered there, its own tables, and a source row that names the kind.
"""
