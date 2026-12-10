# -*- coding: utf-8 -*-
"""
FlooSandbox implementation for the Floo cloud environment.

This module provides a sandbox implementation that integrates with Floo,
a cloud-native sandbox environment service, through the ``floo-sandbox``
Python SDK (``pip install floo-sandbox``). It is modeled on
``AgentbaySandbox``: a ``CloudSandbox`` subclass registered with
``SandboxRegistry``, with the same tool names where Floo supports them.
"""
import logging
import os
import shlex
from typing import Any, Dict, Optional

from ..cloud.cloud_sandbox import CloudSandbox
from ...registry import SandboxRegistry
from ...enums import SandboxType
from ...constant import TIMEOUT

logger = logging.getLogger(__name__)


@SandboxRegistry.register(
    "floo-cloud",  # Virtual image name indicating cloud service
    sandbox_type=SandboxType.FLOO,
    security_level="high",
    timeout=TIMEOUT,
    description="Floo Cloud Sandbox Environment",
)
class FlooSandbox(CloudSandbox):
    """
    Floo cloud sandbox implementation.

    Floo runs isolated code-execution sandboxes: a sandbox's files live
    in a workspace, and a micro-VM attaches while a command runs. This
    class wraps the ``floo-sandbox`` SDK (``App.lookup`` +
    ``Sandbox.create``/``exec``/``filesystem``/``terminate``).

    Features:
    - Cloud-native environment (no local containers)
    - Shell command and Python code execution
    - File read/write/list/create/delete through the sandbox filesystem
    - Session management and lifecycle control
    """

    def __init__(
        self,
        sandbox_id: Optional[str] = None,
        base_url: Optional[str] = None,
        bearer_token: Optional[str] = None,
        sandbox_type: SandboxType = SandboxType.FLOO,
        api_key: Optional[str] = None,
        app_name: str = "agentscope-runtime",
        timeout: int = 600,
        labels: Optional[Dict[str, str]] = None,
        **kwargs,
    ):
        """
        Initialize the Floo sandbox.

        Args:
            sandbox_id: Optional sandbox ID for existing sessions
            base_url: Base URL for the Floo API (optional; sets
                ``FLOO_API_URL`` for the SDK when given)
            bearer_token: Optional bearer token for authentication
            sandbox_type: Type of sandbox (default: FLOO)
            api_key: Floo API key. Falls back to ``FLOO_API_KEY`` (the
                variable the SDK reads), then ``FLOO_KEY``, then
                ``bearer_token``.
            app_name: Floo app the sandbox is created under
            timeout: Sandbox lifetime in seconds
            labels: Optional tags for session organization
            **kwargs: Additional configuration
        """
        self.api_key = (
            api_key
            or os.getenv("FLOO_API_KEY")
            or os.getenv("FLOO_KEY")
            or bearer_token
        )
        if not self.api_key:
            raise ValueError(
                "Floo API key is required. Set FLOO_API_KEY (or FLOO_KEY) "
                "environment variable or pass api_key parameter.",
            )

        self.app_name = app_name
        self.timeout = timeout
        self.labels = labels or {}
        self.base_url = base_url
        self._sandbox_obj = None

        super().__init__(
            sandbox_id=sandbox_id,
            base_url=base_url,
            bearer_token=bearer_token,
            sandbox_type=sandbox_type,
            **kwargs,
        )

    def _initialize_cloud_client(self):
        """
        Initialize the Floo client.

        The SDK reads its key from ``FLOO_API_KEY``, so an explicitly
        passed key (or API base URL) is exported for it here.

        Returns:
            The ``floo_sandbox`` module, used as the client handle.
        """
        try:
            import floo_sandbox
        except ImportError as e:
            raise ImportError(
                "Floo SDK is not installed. Please install it with: "
                "pip install floo-sandbox",
            ) from e

        os.environ["FLOO_API_KEY"] = self.api_key
        if self.base_url:
            os.environ["FLOO_API_URL"] = self.base_url

        logger.info("Floo client initialized successfully")
        return floo_sandbox

    def _create_cloud_sandbox(self) -> Optional[str]:
        """
        Create a new Floo sandbox.

        Returns:
            Sandbox ID if successful, None otherwise
        """
        try:
            app = self.cloud_client.App.lookup(
                self.app_name,
                create_if_missing=True,
            )
            sandbox = self.cloud_client.Sandbox.create(
                app=app,
                image=self.cloud_client.Image.debian_slim(),
                timeout=self.timeout,
            )
            if self.labels:
                sandbox.set_tags(self.labels)
            self._sandbox_obj = sandbox
            logger.info(f"Floo sandbox created: {sandbox.object_id}")
            return sandbox.object_id
        except Exception as e:
            logger.error(f"Error creating Floo sandbox: {e}")
            return None

    def _get_sandbox(self):
        """Return the SDK sandbox object, reconnecting by ID if needed."""
        if self._sandbox_obj is None:
            self._sandbox_obj = self.cloud_client.Sandbox.from_id(
                self._sandbox_id,
            )
        return self._sandbox_obj

    def _delete_cloud_sandbox(self, sandbox_id: str) -> bool:
        """
        Delete a Floo sandbox.

        Args:
            sandbox_id: ID of the sandbox to delete

        Returns:
            True if successful, False otherwise
        """
        try:
            sandbox = self._sandbox_obj
            if sandbox is None or sandbox.object_id != sandbox_id:
                sandbox = self.cloud_client.Sandbox.from_id(sandbox_id)
            sandbox.terminate()
            logger.info(f"Floo sandbox {sandbox_id} deleted successfully")
            return True
        except Exception as e:
            logger.error(f"Error deleting Floo sandbox {sandbox_id}: {e}")
            return False

    def _call_cloud_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> Any:
        """
        Call a tool in the Floo environment.

        Args:
            tool_name: Name of the tool to call
            arguments: Arguments for the tool

        Returns:
            Tool execution result
        """
        try:
            tool_mapping = {
                "run_shell_command": self._execute_command,
                "run_ipython_cell": self._execute_code,
                "read_file": self._read_file,
                "write_file": self._write_file,
                "list_directory": self._list_directory,
                "create_directory": self._create_directory,
                "move_file": self._move_file,
                "delete_file": self._delete_file,
            }

            if tool_name in tool_mapping:
                return tool_mapping[tool_name](arguments)
            return {
                "success": False,
                "error": (
                    f"Tool '{tool_name}' is not supported by the Floo "
                    "sandbox (no browser or GUI surface)."
                ),
                "tool_name": tool_name,
                "arguments": arguments,
            }
        except Exception as e:
            logger.error(f"Error calling tool {tool_name}: {e}")
            return {
                "success": False,
                "error": str(e),
                "tool_name": tool_name,
                "arguments": arguments,
            }

    def _run(self, *args: str) -> Dict[str, Any]:
        """Run a command in the sandbox and collect its output."""
        process = self._get_sandbox().exec(*args)
        output = process.stdout.read()
        error = process.stderr.read()
        exit_code = process.wait()
        return {
            "success": exit_code == 0,
            "output": output,
            "error": error or None,
            "exit_code": exit_code,
        }

    def _execute_command(
        self,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Execute a shell command in Floo."""
        return self._run("sh", "-c", arguments.get("command", ""))

    def _execute_code(
        self,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Execute Python code in Floo."""
        result = self._run("python3", "-c", arguments.get("code", ""))
        return {
            "success": result["success"],
            "output": result["output"],
            "error": result["error"],
        }

    def _read_file(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Read a file from Floo."""
        content = self._get_sandbox().filesystem.read_text(
            arguments.get("path", ""),
        )
        return {"success": True, "content": content, "error": None}

    def _write_file(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Write a file to Floo."""
        self._get_sandbox().filesystem.write_text(
            arguments.get("content", ""),
            arguments.get("path", ""),
        )
        return {"success": True, "error": None}

    def _list_directory(
        self,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """List directory contents in Floo."""
        entries = self._get_sandbox().filesystem.list_files(
            arguments.get("path", "."),
        )
        files = [getattr(entry, "path", str(entry)) for entry in entries]
        return {"success": True, "files": files, "error": None}

    def _create_directory(
        self,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Create a directory in Floo."""
        self._get_sandbox().filesystem.make_directory(
            arguments.get("path", ""),
        )
        return {"success": True, "error": None}

    def _move_file(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Move a file in Floo (the SDK filesystem has no move call)."""
        source = shlex.quote(arguments.get("source", ""))
        destination = shlex.quote(arguments.get("destination", ""))
        result = self._run("sh", "-c", f"mv -- {source} {destination}")
        return {"success": result["success"], "error": result["error"]}

    def _delete_file(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Delete a file in Floo."""
        self._get_sandbox().filesystem.remove(
            arguments.get("path", ""),
            recursive=bool(arguments.get("recursive", False)),
        )
        return {"success": True, "error": None}

    def _get_cloud_provider_name(self) -> str:
        """Get the name of the cloud provider."""
        return "Floo"

    def list_tools(self, tool_type: Optional[str] = None) -> Dict[str, Any]:
        """
        List available tools in the Floo sandbox.

        Args:
            tool_type: Optional filter for tool type (e.g., "file")

        Returns:
            Dictionary containing available tools organized by type
        """
        tools_by_type = {
            "file": [
                "read_file",
                "write_file",
                "list_directory",
                "create_directory",
                "move_file",
                "delete_file",
            ],
            "command": ["run_shell_command", "run_ipython_cell"],
        }

        if tool_type:
            tools = tools_by_type.get(tool_type, [])
            return {
                "tools": tools,
                "tool_type": tool_type,
                "sandbox_id": self._sandbox_id,
                "total_count": len(tools),
            }

        all_tools = []
        for tool_list in tools_by_type.values():
            all_tools.extend(tool_list)

        return {
            "tools": all_tools,
            "tools_by_type": tools_by_type,
            "tool_type": tool_type,
            "sandbox_id": self._sandbox_id,
            "total_count": len(all_tools),
        }

    def get_session_info(self) -> Dict[str, Any]:
        """
        Get information about the Floo sandbox session.

        Returns:
            Dictionary containing session information
        """
        return {
            "session_id": self._sandbox_id,
            "app_name": self.app_name,
            "cloud_provider": self._get_cloud_provider_name(),
        }
