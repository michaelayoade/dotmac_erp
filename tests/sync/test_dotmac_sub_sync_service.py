"""
Tests for Dotmac Sub Sync Service.

Tests the business logic for syncing Sub entities to the ERP system.
Uses mocking for database operations since sync models use PostgreSQL-specific features.
"""

import uuid
from datetime import datetime, timezone

try:
    from datetime import UTC  # type: ignore
except ImportError:  # pragma: no cover
    UTC = timezone.utc

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from app.schemas.sync.sub_operational import (
    SubMaterialRequestItemPayload,
    SubMaterialRequestPayload,
    SubProjectPayload,
    SubTicketPayload,
    SubWorkOrderPayload,
)
from app.services.sync.dotmac_sub_sync_service import (
    SOURCE_STATUS_MAP,
    PROJECT_STATUS_MAP,
    TASK_STATUS_MAP,
    TICKET_STATUS_MAP,
    DotMacSubSyncService,
)


@pytest.fixture
def mock_db():
    """Create a mock database session."""
    return MagicMock()


@pytest.fixture
def service(mock_db):
    """Create a service instance with mocked db."""
    return DotMacSubSyncService(mock_db)


@pytest.fixture
def org_id():
    """Sample organization ID."""
    return uuid.UUID("00000000-0000-0000-0000-000000000001")


class TestStatusMappings:
    """Test the Sub status mappings are correctly defined."""

    def test_project_status_map_keys(self):
        """Project status map should have common Sub statuses."""
        expected_keys = {
            "planned",
            "active",
            "on_hold",
            "completed",
            "cancelled",
            "canceled",
        }
        assert expected_keys.issubset(set(PROJECT_STATUS_MAP.keys()))

    def test_ticket_status_map_keys(self):
        """Ticket status map should have common Sub statuses."""
        expected_keys = {"open", "active", "in_progress", "resolved", "closed"}
        assert expected_keys.issubset(set(TICKET_STATUS_MAP.keys()))

    def test_task_status_map_keys(self):
        """Task status map should have common Sub statuses."""
        expected_keys = {"draft", "scheduled", "active", "in_progress", "completed"}
        assert expected_keys.issubset(set(TASK_STATUS_MAP.keys()))

    def test_sub_sync_status_map_keys(self):
        """Sub sync status map should handle all common statuses."""
        expected_keys = {"active", "completed", "cancelled", "archived"}
        assert expected_keys.issubset(set(SOURCE_STATUS_MAP.keys()))


class TestGenerateUniqueCode:
    """Test the unique code generation."""

    def test_generate_code_format(self, service):
        """Generated code should have prefix-hash format."""
        code = service._generate_unique_code("Sub", "test-uuid-123")
        assert code.startswith("Sub-")
        assert len(code) <= 20

    def test_generate_code_deterministic(self, service):
        """Same input should produce same code."""
        source_reference = "550e8400-e29b-41d4-a716-446655440000"
        code1 = service._generate_unique_code("Sub", source_reference)
        code2 = service._generate_unique_code("Sub", source_reference)
        assert code1 == code2

    def test_generate_code_different_inputs(self, service):
        """Different inputs should produce different codes."""
        code1 = service._generate_unique_code("Sub", "uuid-1")
        code2 = service._generate_unique_code("Sub", "uuid-2")
        assert code1 != code2

    def test_generate_code_max_length(self, service):
        """Code should respect max_len parameter."""
        code = service._generate_unique_code("PREFIX", "long-uuid-value", max_len=15)
        assert len(code) <= 15

    def test_generate_code_uppercase(self, service):
        """Hash portion should be uppercase."""
        code = service._generate_unique_code("Sub", "test")
        hash_part = code.split("-")[1]
        assert hash_part == hash_part.upper()


class TestSyncProject:
    """Test project sync operations."""

    def test_sync_new_project(self, service, org_id, mock_db):
        """Syncing a new project should create both Project and SourceCorrelation."""
        # Arrange
        source_reference = str(uuid.uuid4())
        payload = SubProjectPayload(
            source_reference=source_reference,
            name="Test Project",
            code="PROJ-001",
            status="active",
            customer_name="Test Customer",
        )

        # Mock _get_mapping to return None (new project)
        mock_db.scalar.return_value = None

        # Act
        with patch.object(service, "_get_mapping", return_value=None):
            with patch.object(service, "_create_project") as mock_create:
                mock_project = MagicMock()
                mock_project.project_id = uuid.uuid4()
                mock_create.return_value = mock_project

                service.sync_project(org_id, payload)

        # Assert
        mock_create.assert_called_once()
        mock_db.add.assert_called()  # SourceCorrelation added

    def test_sync_existing_project(self, service, org_id, mock_db):
        """Syncing an existing project should update both records."""
        # Arrange
        source_reference = str(uuid.uuid4())
        existing_mapping = MagicMock()
        existing_mapping.local_entity_id = uuid.uuid4()

        existing_project = MagicMock()
        mock_db.get.return_value = existing_project

        payload = SubProjectPayload(
            source_reference=source_reference,
            name="Updated Project Name",
            code="PROJ-001",
            status="completed",
        )

        # Act
        with patch.object(service, "_get_mapping", return_value=existing_mapping):
            with patch.object(service, "_update_project") as mock_update:
                with patch.object(service, "_update_mapping") as mock_update_mapping:
                    mapping = service.sync_project(org_id, payload)

        # Assert
        mock_update.assert_called_once_with(existing_project, payload)
        mock_update_mapping.assert_called_once()
        assert mapping == existing_mapping

    def test_sync_project_recreates_missing_local(self, service, org_id, mock_db):
        """Missing local project should be recreated and mapping updated."""
        source_reference = str(uuid.uuid4())
        existing_mapping = MagicMock()
        existing_mapping.local_entity_id = uuid.uuid4()
        mock_db.get.return_value = None

        payload = SubProjectPayload(
            source_reference=source_reference,
            name="Recovered Project",
            code="PROJ-RECOVER",
            status="active",
        )

        with patch.object(service, "_get_mapping", return_value=existing_mapping):
            with patch.object(service, "_create_project") as mock_create:
                mock_project = MagicMock()
                mock_project.project_id = uuid.uuid4()
                mock_create.return_value = mock_project

                mapping = service.sync_project(org_id, payload)

        assert mapping.local_entity_id == mock_project.project_id
        mock_create.assert_called_once()


class TestSyncTicket:
    """Test ticket sync operations."""

    def test_sync_new_ticket(self, service, org_id, mock_db):
        """Syncing a new ticket should create both Ticket and SourceCorrelation."""
        source_reference = str(uuid.uuid4())
        payload = SubTicketPayload(
            source_reference=source_reference,
            subject="Test Ticket",
            ticket_number="TKT-001",
            status="open",
            customer_name="Test Customer",
        )

        with patch.object(service, "_get_mapping", return_value=None):
            with patch.object(service, "_create_ticket") as mock_create:
                mock_ticket = MagicMock()
                mock_ticket.ticket_id = uuid.uuid4()
                mock_create.return_value = mock_ticket

                service.sync_ticket(org_id, payload)

        mock_create.assert_called_once()
        mock_db.add.assert_called()

    def test_sync_ticket_recreates_missing_local(self, service, org_id, mock_db):
        """Missing local ticket should be recreated and mapping updated."""
        source_reference = str(uuid.uuid4())
        existing_mapping = MagicMock()
        existing_mapping.local_entity_id = uuid.uuid4()
        mock_db.get.return_value = None

        payload = SubTicketPayload(
            source_reference=source_reference,
            subject="Recovered Ticket",
            ticket_number="TKT-RECOVER",
            status="open",
        )

        with patch.object(service, "_get_mapping", return_value=existing_mapping):
            with patch.object(service, "_create_ticket") as mock_create:
                mock_ticket = MagicMock()
                mock_ticket.ticket_id = uuid.uuid4()
                mock_create.return_value = mock_ticket

                mapping = service.sync_ticket(org_id, payload)

        assert mapping.local_entity_id == mock_ticket.ticket_id
        mock_create.assert_called_once()

    def test_sync_ticket_status_mapping(self, service, org_id, mock_db):
        """Ticket status should be mapped correctly from Sub status."""
        from app.models.support.ticket import TicketStatus

        # Test different status mappings
        assert TICKET_STATUS_MAP.get("open") == TicketStatus.OPEN
        assert TICKET_STATUS_MAP.get("resolved") == TicketStatus.RESOLVED
        assert TICKET_STATUS_MAP.get("closed") == TicketStatus.CLOSED

    def test_create_ticket_maps_description(self, service, org_id):
        """Ticket description should be mapped from Sub payload."""
        payload = SubTicketPayload(
            source_reference=str(uuid.uuid4()),
            subject="Ticket with description",
            status="open",
            description="Customer reported intermittent outage",
        )

        ticket = service._create_ticket(org_id, payload)

        assert ticket.description == "Customer reported intermittent outage"

    def test_update_ticket_maps_description(self, service):
        """Existing ticket description should update from Sub payload."""
        ticket = MagicMock()
        payload = SubTicketPayload(
            source_reference=str(uuid.uuid4()),
            subject="Updated subject",
            status="open",
            description="Updated from Sub",
        )

        service._update_ticket(ticket, payload)

        assert ticket.description == "Updated from Sub"

    def test_update_ticket_keeps_description_when_missing(self, service):
        """Description should not be cleared when Sub omits/nulls description."""
        ticket = MagicMock()
        ticket.description = "Keep me"
        payload = SubTicketPayload(
            source_reference=str(uuid.uuid4()),
            subject="Updated subject",
            status="open",
            description=None,
        )

        service._update_ticket(ticket, payload)

        assert ticket.description == "Keep me"

    def test_build_ticket_source_payload_includes_new_fields(self, service):
        """source_payload should include comments/activity_log with metadata."""
        payload = SubTicketPayload(
            source_reference=str(uuid.uuid4()),
            subject="Test",
            status="open",
            description="Desc",
            metadata={"source": "sub"},
            comments=[{"id": "c-1", "body": "First comment"}],
            activity_log=[{"id": "a-1", "action": "status_changed"}],
        )

        source_payload = service._build_ticket_source_payload(payload)

        assert source_payload is not None
        assert source_payload["source"] == "sub"
        assert source_payload["description"] == "Desc"
        assert source_payload["comments"][0]["id"] == "c-1"
        assert source_payload["activity_log"][0]["id"] == "a-1"

    def test_sync_ticket_comments_invalid_item_continues(self, service, org_id):
        """Malformed comment items should be captured as item-level errors."""
        ticket = MagicMock()
        ticket.ticket_id = uuid.uuid4()

        with patch.object(
            service, "_upsert_sub_comment_item", return_value=(MagicMock(), 0)
        ) as mock_upsert:
            processed, dedupe_hits, errors = service._sync_ticket_comments(
                org_id,
                ticket,
                [
                    {"body": "missing-id"},
                    {"id": "c-1", "body": "ok", "is_internal": False},
                ],
            )

        assert processed == 1
        assert dedupe_hits == 0
        assert len(errors) == 1
        mock_upsert.assert_called_once()

    def test_sync_ticket_activity_skips_duplicate_comment_entries(
        self, service, org_id
    ):
        """Activity comment entries duplicated in comments[] should be skipped."""
        ticket = MagicMock()
        ticket.ticket_id = uuid.uuid4()
        ticket.ticket_number = "TKT-001"

        with patch.object(service, "_upsert_sub_activity_item") as mock_upsert:
            processed, dedupe_hits, errors = service._sync_ticket_activity(
                org_id,
                ticket,
                raw_activity=[{"kind": "comment", "id": "c-1", "body": "same"}],
                raw_comments=[{"id": "c-1", "body": "same"}],
            )

        assert processed == 0
        assert dedupe_hits == 1
        assert errors == []
        mock_upsert.assert_not_called()

    def test_upsert_sub_comment_item_dedupe_hit(self, service, org_id, mock_db):
        """Existing sync mapping should update existing comment instead of inserting duplicate."""
        from app.models.sync.sync_entity import SyncStatus
        from app.schemas.sync.sub_operational import SubTicketCommentItem

        ticket = MagicMock()
        ticket.ticket_id = uuid.uuid4()
        ticket.ticket_number = "TKT-001"

        existing_comment = MagicMock()
        existing_comment.comment_id = uuid.uuid4()

        existing_sync = MagicMock()
        existing_sync.target_id = existing_comment.comment_id
        existing_sync.sync_status = SyncStatus.SYNCED

        mock_db.scalar.return_value = existing_sync
        mock_db.get.return_value = existing_comment

        item = SubTicketCommentItem(
            id="comment-1",
            body="Updated body",
            is_internal=True,
        )

        _, dedupe = service._upsert_sub_comment_item(org_id, ticket, item)

        assert dedupe == 1
        mock_db.add.assert_not_called()

    def test_upsert_sub_activity_item_dedupe_hit(self, service, org_id, mock_db):
        """Existing activity sync mapping should dedupe on replay."""
        from app.models.sync.sync_entity import SyncStatus
        from app.schemas.sync.sub_operational import SubTicketActivityEntry

        ticket = MagicMock()
        ticket.ticket_id = uuid.uuid4()
        ticket.ticket_number = "TKT-001"

        existing_comment = MagicMock()
        existing_comment.comment_id = uuid.uuid4()

        existing_sync = MagicMock()
        existing_sync.target_id = existing_comment.comment_id
        existing_sync.sync_status = SyncStatus.SYNCED

        mock_db.scalar.return_value = existing_sync
        mock_db.get.return_value = existing_comment

        entry = SubTicketActivityEntry(
            kind="event",
            id="event-1",
            event_type="status_changed",
            status="resolved",
            details={"from": "open", "to": "resolved"},
        )

        _, dedupe = service._upsert_sub_activity_item(org_id, ticket, entry)

        assert dedupe == 1
        mock_db.add.assert_not_called()

    def test_resolve_sub_person_id_accepts_employee_id(self, service, org_id, mock_db):
        """author_person_id fallback should resolve employee_id -> person_id."""
        person_id = uuid.uuid4()

        mock_employee = MagicMock()
        mock_employee.organization_id = org_id
        mock_employee.person_id = person_id

        # First db.get(Person, external_id) -> None; then db.get(Employee, external_id) -> employee
        mock_db.get.side_effect = [None, mock_employee]

        resolved = service._resolve_sub_person_id(org_id, str(uuid.uuid4()))

        assert resolved == person_id


class TestSyncWorkOrder:
    """Test work order (task) sync operations."""

    def test_sync_new_work_order_with_project(self, service, org_id, mock_db):
        """Work order with project reference should link to that project."""
        source_reference = str(uuid.uuid4())
        project_source_reference = str(uuid.uuid4())
        project_local_id = uuid.uuid4()

        payload = SubWorkOrderPayload(
            source_reference=source_reference,
            title="Test Work Order",
            status="active",
            project_source_reference=project_source_reference,
        )

        with patch.object(service, "_get_mapping", return_value=None):
            with patch.object(
                service, "_resolve_project_id", return_value=project_local_id
            ):
                with patch.object(service, "_resolve_ticket_id", return_value=None):
                    with patch.object(
                        service, "_resolve_employee_id", return_value=None
                    ):
                        with patch.object(service, "_create_task") as mock_create:
                            mock_task = MagicMock()
                            mock_task.task_id = uuid.uuid4()
                            mock_create.return_value = mock_task

                            service.sync_work_order(org_id, payload)

        mock_create.assert_called_once()
        # Verify project_id was passed
        call_args = mock_create.call_args
        assert call_args[0][2] == project_local_id  # project_id argument

    def test_sync_work_order_without_project_creates_default(
        self, service, org_id, mock_db
    ):
        """Work order without project should use default project."""
        source_reference = str(uuid.uuid4())
        default_project_id = uuid.uuid4()

        payload = SubWorkOrderPayload(
            source_reference=source_reference,
            title="Orphan Work Order",
            status="active",
        )

        with patch.object(service, "_get_mapping", return_value=None):
            with patch.object(service, "_resolve_project_id", return_value=None):
                with patch.object(service, "_resolve_ticket_id", return_value=None):
                    with patch.object(
                        service, "_resolve_employee_id", return_value=None
                    ):
                        with patch.object(
                            service,
                            "_get_or_create_default_project",
                            return_value=default_project_id,
                        ):
                            with patch.object(service, "_create_task") as mock_create:
                                mock_task = MagicMock()
                                mock_task.task_id = uuid.uuid4()
                                mock_create.return_value = mock_task

                                service.sync_work_order(org_id, payload)

        # Verify default project was used
        call_args = mock_create.call_args
        assert call_args[0][2] == default_project_id

    def test_sync_work_order_recreates_missing_local(self, service, org_id, mock_db):
        """Missing local work order should be recreated and mapping updated."""
        source_reference = str(uuid.uuid4())
        default_project_id = uuid.uuid4()
        existing_mapping = MagicMock()
        existing_mapping.local_entity_id = uuid.uuid4()
        mock_db.get.return_value = None

        payload = SubWorkOrderPayload(
            source_reference=source_reference,
            title="Recovered Work Order",
            status="active",
        )

        with patch.object(service, "_get_mapping", return_value=existing_mapping):
            with patch.object(service, "_resolve_project_id", return_value=None):
                with patch.object(service, "_resolve_ticket_id", return_value=None):
                    with patch.object(
                        service, "_resolve_employee_id", return_value=None
                    ):
                        with patch.object(
                            service,
                            "_get_or_create_default_project",
                            return_value=default_project_id,
                        ):
                            with patch.object(service, "_create_task") as mock_create:
                                mock_task = MagicMock()
                                mock_task.task_id = uuid.uuid4()
                                mock_create.return_value = mock_task

                                mapping = service.sync_work_order(org_id, payload)

        assert mapping.local_entity_id == mock_task.task_id
        mock_create.assert_called_once()


class TestResolveEmployeeId:
    """Test employee ID resolution from email."""

    def test_resolve_employee_by_work_email(self, service, org_id, mock_db):
        """Should find employee by Person.email."""
        employee_id = uuid.uuid4()
        mock_db.scalar.return_value = employee_id

        result = service._resolve_employee_id(org_id, "john@company.com")

        assert result == employee_id
        mock_db.scalar.assert_called()

    def test_resolve_employee_none_email(self, service, org_id):
        """Should return None for None email."""
        result = service._resolve_employee_id(org_id, None)
        assert result is None

    def test_resolve_employee_empty_email(self, service, org_id):
        """Should return None for empty email."""
        result = service._resolve_employee_id(org_id, "")
        assert result is None


class TestPriorityMappings:
    """Test priority mapping helper methods."""

    def test_map_ticket_priority_low(self, service):
        """Should map 'low' to LOW priority."""
        from app.models.support.ticket import TicketPriority

        result = service._map_ticket_priority("low")
        assert result == TicketPriority.LOW

    def test_map_ticket_priority_high(self, service):
        """Should map 'high' to HIGH priority."""
        from app.models.support.ticket import TicketPriority

        result = service._map_ticket_priority("high")
        assert result == TicketPriority.HIGH

    def test_map_ticket_priority_critical_to_urgent(self, service):
        """Should map 'critical' to URGENT priority."""
        from app.models.support.ticket import TicketPriority

        result = service._map_ticket_priority("critical")
        assert result == TicketPriority.URGENT

    def test_map_ticket_priority_default(self, service):
        """Should default to MEDIUM for unknown priority."""
        from app.models.support.ticket import TicketPriority

        result = service._map_ticket_priority("unknown")
        assert result == TicketPriority.MEDIUM

    def test_map_ticket_priority_none(self, service):
        """Should default to MEDIUM for None priority."""
        from app.models.support.ticket import TicketPriority

        result = service._map_ticket_priority(None)
        assert result == TicketPriority.MEDIUM

    def test_map_task_priority_low(self, service):
        """Should map 'low' to LOW priority."""
        from app.models.pm.task import TaskPriority

        result = service._map_task_priority("low")
        assert result == TaskPriority.LOW

    def test_map_task_priority_urgent(self, service):
        """Should map 'urgent' to URGENT priority."""
        from app.models.pm.task import TaskPriority

        result = service._map_task_priority("urgent")
        assert result == TaskPriority.URGENT


class TestProjectTypeMapping:
    """Test project type mapping."""

    def test_map_project_type_internal(self, service):
        """Should map 'internal' to INTERNAL type."""
        from app.models.finance.core_org.project import ProjectType

        result = service._map_project_type("internal")
        assert result == ProjectType.INTERNAL

    def test_map_project_type_client(self, service):
        """Should map 'client' to CLIENT type."""
        from app.models.finance.core_org.project import ProjectType

        result = service._map_project_type("client")
        assert result == ProjectType.CLIENT

    def test_map_project_type_fiber(self, service):
        """Should map 'fiber' to FIBER_OPTICS_INSTALLATION type."""
        from app.models.finance.core_org.project import ProjectType

        result = service._map_project_type("fiber")
        assert result == ProjectType.FIBER_OPTICS_INSTALLATION

    def test_map_project_type_default(self, service):
        """Should default to CLIENT for unknown type."""
        from app.models.finance.core_org.project import ProjectType

        result = service._map_project_type("unknown")
        assert result == ProjectType.CLIENT

    def test_map_project_type_none(self, service):
        """Should default to CLIENT for None type."""
        from app.models.finance.core_org.project import ProjectType

        result = service._map_project_type(None)
        assert result == ProjectType.CLIENT


class TestInventorySync:
    """Test inventory sync methods for Sub."""

    def test_list_inventory_items_empty(self, service, org_id):
        """Should return empty list when no items match."""
        # Mock the database execute to return empty results
        service.db.execute.return_value.all.return_value = []
        service.db.scalar.return_value = 0

        result = service.list_inventory_items(org_id)

        assert result.items == []
        assert result.total_count == 0
        assert result.has_more is False

    @patch("app.services.inventory.balance.InventoryBalanceService")
    def test_list_inventory_items_with_data(self, mock_balance_class, service, org_id):
        """Should return items with stock data."""
        # Create mock item and category
        mock_item = MagicMock()
        mock_item.item_id = uuid.uuid4()
        mock_item.item_code = "ITEM001"
        mock_item.item_name = "Test Item"
        mock_item.description = "A test item"
        mock_item.base_uom = "PCS"
        mock_item.reorder_point = Decimal("10")
        mock_item.list_price = Decimal("100.00")
        mock_item.currency_code = "NGN"
        mock_item.barcode = "1234567890"

        mock_category = MagicMock()
        mock_category.category_code = "NETWORK"
        mock_category.category_name = "Network Equipment"

        # Mock database results
        service.db.execute.return_value.all.return_value = [(mock_item, mock_category)]
        service.db.scalar.return_value = 1

        # Mock batch stock levels (returns dict[UUID, tuple[on_hand, reserved]])
        mock_balance_class.get_batch_stock_levels.return_value = {
            mock_item.item_id: (Decimal("50"), Decimal("5")),
        }

        result = service.list_inventory_items(org_id, include_zero_stock=True)

        assert len(result.items) == 1
        item = result.items[0]
        assert item.item_code == "ITEM001"
        assert item.item_name == "Test Item"
        assert item.category_code == "NETWORK"
        assert item.quantity_on_hand == Decimal("50")
        assert item.quantity_reserved == Decimal("5")
        assert item.quantity_available == Decimal("45")

    @patch("app.services.inventory.balance.InventoryBalanceService")
    def test_list_inventory_items_only_with_available_serials_filters_items(
        self, mock_balance_class, service, org_id
    ):
        """Serial filter should keep only serial-tracked items with available serials."""
        serial_item = MagicMock()
        serial_item.item_id = uuid.uuid4()
        serial_item.item_code = "SER001"
        serial_item.item_name = "Serial Item"
        serial_item.description = None
        serial_item.base_uom = "PCS"
        serial_item.reorder_point = Decimal("0")
        serial_item.list_price = None
        serial_item.currency_code = "NGN"
        serial_item.barcode = None

        non_serial_available = MagicMock()
        non_serial_available.item_id = uuid.uuid4()
        non_serial_available.item_code = "NS001"
        non_serial_available.item_name = "Non Serial"
        non_serial_available.description = None
        non_serial_available.base_uom = "PCS"
        non_serial_available.reorder_point = Decimal("0")
        non_serial_available.list_price = None
        non_serial_available.currency_code = "NGN"
        non_serial_available.barcode = None

        no_available_serial = MagicMock()
        no_available_serial.item_id = uuid.uuid4()
        no_available_serial.item_code = "SER002"
        no_available_serial.item_name = "Tracked But Empty"
        no_available_serial.description = None
        no_available_serial.base_uom = "PCS"
        no_available_serial.reorder_point = Decimal("0")
        no_available_serial.list_price = None
        no_available_serial.currency_code = "NGN"
        no_available_serial.barcode = None

        service.db.execute.side_effect = [
            MagicMock(
                all=MagicMock(
                    return_value=[
                        (serial_item, None),
                        (non_serial_available, None),
                        (no_available_serial, None),
                    ]
                )
            ),
            MagicMock(all=MagicMock(return_value=[])),
        ]

        mock_balance_class.get_batch_stock_levels.return_value = {
            serial_item.item_id: (Decimal("2"), Decimal("0")),
            non_serial_available.item_id: (Decimal("5"), Decimal("0")),
            no_available_serial.item_id: (Decimal("4"), Decimal("0")),
        }
        service._get_items_with_available_serials = MagicMock(
            return_value={serial_item.item_id}
        )

        result = service.list_inventory_items(
            org_id,
            only_with_available_serials=True,
            include_zero_stock=True,
        )

        assert [item.item_code for item in result.items] == ["SER001"]
        service._get_items_with_available_serials.assert_called_once_with(
            org_id,
            [
                serial_item.item_id,
                non_serial_available.item_id,
                no_available_serial.item_id,
            ],
            warehouse_id=None,
        )

    def test_get_inventory_item_detail_not_found(self, service, org_id):
        """Should return None when item not found."""
        service.db.get.return_value = None

        result = service.get_inventory_item_detail(org_id, uuid.uuid4())

        assert result is None

    @patch("app.services.inventory.balance.InventoryBalanceService")
    def test_get_inventory_item_detail_success(
        self, mock_balance_class, service, org_id
    ):
        """Should return detailed item info with warehouse breakdown."""
        item_id = uuid.uuid4()
        category_id = uuid.uuid4()
        warehouse_id = uuid.uuid4()

        # Mock item
        mock_item = MagicMock()
        mock_item.item_id = item_id
        mock_item.item_code = "ROUTER001"
        mock_item.item_name = "Wireless Router"
        mock_item.description = "High-speed wireless router"
        mock_item.category_id = category_id
        mock_item.base_uom = "UNIT"
        mock_item.reorder_point = Decimal("5")
        mock_item.list_price = Decimal("25000.00")
        mock_item.currency_code = "NGN"
        mock_item.barcode = "RTR-001"
        mock_item.track_serial_numbers = True
        mock_item.organization_id = org_id

        # Mock category
        mock_category = MagicMock()
        mock_category.category_code = "NETWORK"
        mock_category.category_name = "Network Equipment"

        # Mock stock summary
        mock_wh_balance = MagicMock()
        mock_wh_balance.warehouse_id = warehouse_id
        mock_wh_balance.warehouse_code = "WH-MAIN"
        mock_wh_balance.warehouse_name = "Main Warehouse"
        mock_wh_balance.quantity_on_hand = Decimal("20")
        mock_wh_balance.quantity_reserved = Decimal("3")
        mock_wh_balance.quantity_available = Decimal("17")

        mock_summary = MagicMock()
        mock_summary.total_on_hand = Decimal("20")
        mock_summary.total_reserved = Decimal("3")
        mock_summary.total_available = Decimal("17")
        mock_summary.warehouses = [mock_wh_balance]

        # Configure mocks
        def mock_get(model, entity_id):
            if entity_id == item_id:
                return mock_item
            if entity_id == category_id:
                return mock_category
            return None

        service.db.get.side_effect = mock_get
        mock_balance_class.get_item_stock_summary.return_value = mock_summary
        service.db.execute.return_value.all.return_value = [
            (warehouse_id, "SN-001"),
            (warehouse_id, "SN-002"),
        ]

        result = service.get_inventory_item_detail(org_id, item_id)

        assert result is not None
        assert result.item_code == "ROUTER001"
        assert result.item_name == "Wireless Router"
        assert result.track_serial_numbers is True
        assert result.total_on_hand == Decimal("20")
        assert result.total_reserved == Decimal("3")
        assert result.total_available == Decimal("17")
        assert len(result.warehouses) == 1
        assert result.warehouses[0].warehouse_code == "WH-MAIN"
        assert result.warehouses[0].warehouse_name == "Main Warehouse"
        assert result.warehouses[0].serial_numbers == ["SN-001", "SN-002"]

    @patch("app.services.inventory.balance.InventoryBalanceService")
    def test_get_inventory_item_detail_omits_serial_query_for_non_serial_item(
        self, mock_balance_class, service, org_id
    ):
        """Non-serial items should not query or expose serial lists."""
        item_id = uuid.uuid4()

        mock_item = MagicMock()
        mock_item.item_id = item_id
        mock_item.item_code = "SWITCH001"
        mock_item.item_name = "Network Switch"
        mock_item.description = None
        mock_item.category_id = None
        mock_item.base_uom = "UNIT"
        mock_item.reorder_point = None
        mock_item.list_price = None
        mock_item.currency_code = "NGN"
        mock_item.barcode = None
        mock_item.track_serial_numbers = False
        mock_item.organization_id = org_id

        mock_wh_balance = MagicMock()
        mock_wh_balance.warehouse_id = uuid.uuid4()
        mock_wh_balance.warehouse_code = "WH-01"
        mock_wh_balance.warehouse_name = "Primary"
        mock_wh_balance.quantity_on_hand = Decimal("8")
        mock_wh_balance.quantity_reserved = Decimal("1")
        mock_wh_balance.quantity_available = Decimal("7")

        mock_summary = MagicMock()
        mock_summary.total_on_hand = Decimal("8")
        mock_summary.total_reserved = Decimal("1")
        mock_summary.total_available = Decimal("7")
        mock_summary.warehouses = [mock_wh_balance]

        service.db.get.return_value = mock_item
        mock_balance_class.get_item_stock_summary.return_value = mock_summary

        result = service.get_inventory_item_detail(org_id, item_id)

        assert result is not None
        assert result.track_serial_numbers is False
        assert result.warehouses[0].serial_numbers == []
        service.db.execute.assert_not_called()

    @patch("app.services.inventory.balance.InventoryBalanceService")
    def test_list_inventory_items_filtered_pagination(
        self, mock_balance_class, service, org_id
    ):
        """Filtered pagination should count and page based on available stock."""
        mock_item1 = MagicMock()
        mock_item1.item_id = uuid.uuid4()
        mock_item1.item_code = "ITEM001"
        mock_item1.item_name = "Item 1"
        mock_item1.description = None
        mock_item1.base_uom = "PCS"
        mock_item1.reorder_point = Decimal("0")
        mock_item1.list_price = None
        mock_item1.currency_code = "NGN"
        mock_item1.barcode = None

        mock_item2 = MagicMock()
        mock_item2.item_id = uuid.uuid4()
        mock_item2.item_code = "ITEM002"
        mock_item2.item_name = "Item 2"
        mock_item2.description = None
        mock_item2.base_uom = "PCS"
        mock_item2.reorder_point = Decimal("0")
        mock_item2.list_price = None
        mock_item2.currency_code = "NGN"
        mock_item2.barcode = None

        mock_item3 = MagicMock()
        mock_item3.item_id = uuid.uuid4()
        mock_item3.item_code = "ITEM003"
        mock_item3.item_name = "Item 3"
        mock_item3.description = None
        mock_item3.base_uom = "PCS"
        mock_item3.reorder_point = Decimal("0")
        mock_item3.list_price = None
        mock_item3.currency_code = "NGN"
        mock_item3.barcode = None

        mock_category = MagicMock()
        mock_category.category_code = "CAT"
        mock_category.category_name = "Category"

        page1 = MagicMock()
        page1.all.return_value = [
            (mock_item1, mock_category),
            (mock_item2, mock_category),
        ]
        page2 = MagicMock()
        page2.all.return_value = [(mock_item3, mock_category)]
        page3 = MagicMock()
        page3.all.return_value = []
        service.db.execute.side_effect = [page1, page2, page3]

        # Mock batch stock levels for each page of results
        # Page 1: item1 has 0 on-hand (filtered out), item2 has 5
        # Page 2: item3 has 10
        def batch_stock_side_effect(_db, _org, item_ids, _wh=None):
            stock = {}
            for iid in item_ids:
                if iid == mock_item1.item_id:
                    stock[iid] = (Decimal("0"), Decimal("0"))
                elif iid == mock_item2.item_id:
                    stock[iid] = (Decimal("5"), Decimal("0"))
                else:
                    stock[iid] = (Decimal("10"), Decimal("0"))
            return stock

        mock_balance_class.get_batch_stock_levels.side_effect = batch_stock_side_effect

        result = service.list_inventory_items(org_id, limit=1)

        assert result.total_count == 2  # item1 filtered out (0 available)
        assert result.has_more is True
        assert len(result.items) == 1
        assert result.items[0].item_code in {"ITEM002", "ITEM003"}

    def test_get_categories(self, service, org_id):
        """Should return list of categories."""
        # Mock execute result
        service.db.execute.return_value.all.return_value = [
            ("NETWORK", "Network Equipment"),
            ("CABLES", "Cables and Wiring"),
        ]

        result = service.get_categories(org_id)

        assert len(result) == 2
        assert result[0] == {"code": "NETWORK", "name": "Network Equipment"}
        assert result[1] == {"code": "CABLES", "name": "Cables and Wiring"}

    def test_get_warehouses(self, service, org_id):
        """Should return list of warehouses."""
        wh_id1 = uuid.uuid4()
        wh_id2 = uuid.uuid4()

        service.db.execute.return_value.all.return_value = [
            (wh_id1, "WH-MAIN", "Main Warehouse"),
            (wh_id2, "WH-FIELD", "Field Stock"),
        ]

        result = service.get_warehouses(org_id)

        assert len(result) == 2
        assert result[0]["code"] == "WH-MAIN"
        assert result[0]["name"] == "Main Warehouse"
        assert result[1]["code"] == "WH-FIELD"


# ============ New Sub adapter Endpoint Tests ============


class TestCreateMaterialRequest:
    """Test create_material_request for Sub material request sync."""

    def test_create_material_request_upserts_existing(self, service, org_id, mock_db):
        """Should return existing request unchanged for identical duplicate send."""
        from app.models.inventory.material_request import (
            MaterialRequestStatus,
            MaterialRequestType,
        )

        existing_mr = MagicMock()
        existing_mr.request_id = uuid.uuid4()
        existing_mr.request_number = "MAT-MR-2026-00001"
        existing_mr.status = MaterialRequestStatus.ISSUED
        existing_mr.request_type = MaterialRequestType.ISSUE
        existing_mr.schedule_date = None
        existing_mr.requested_by_id = None
        existing_mr.project_id = None
        existing_mr.ticket_id = None
        existing_mr.remarks = None

        existing_line = MagicMock()
        existing_line.item_id = uuid.uuid4()
        existing_line.sequence = 1
        existing_line.inventory_item_id = uuid.uuid4()
        existing_line.warehouse_id = uuid.uuid4()
        existing_line.requested_qty = Decimal("5")
        existing_line.uom = "Nos"
        existing_mr.items = [existing_line]

        mock_item = MagicMock()
        mock_item.item_id = existing_line.inventory_item_id
        mock_item.base_uom = "Nos"
        mock_item.track_lots = False
        mock_item.organization_id = org_id
        mock_item.item_code = "ITEM001"
        mock_db.get.return_value = mock_item
        wh_id = existing_line.warehouse_id

        # locked existing MR lookup -> item lookup -> warehouse lookup
        mock_db.scalar.side_effect = [existing_mr, mock_item, wh_id]

        source_request_id = uuid.uuid4()
        payload = SubMaterialRequestPayload(
            source_request_id=source_request_id,
            request_type="ISSUE",
            status="issued",
            items=[
                SubMaterialRequestItemPayload(
                    item_code="ITEM001",
                    quantity=Decimal("5"),
                    from_warehouse_code="Stores - DT",
                )
            ],
        )

        result = service.create_material_request(org_id, payload)

        assert result.request_id == existing_mr.request_id
        assert result.request_number == "MAT-MR-2026-00001"
        assert result.source_request_id == str(source_request_id)
        mock_db.add.assert_not_called()

    def test_create_material_request_happy_path(self, service, org_id, mock_db):
        """Should create MR with items and return response."""

        mock_item = MagicMock()
        mock_item.item_id = uuid.uuid4()
        mock_item.base_uom = "METER"
        mock_item.track_lots = False
        mock_item.organization_id = org_id
        mock_item.item_code = "ITEM001"
        mock_db.get.return_value = mock_item
        wh_id = uuid.uuid4()
        # locked existing MR lookup -> item lookup -> warehouse lookup
        fiscal_period = MagicMock()
        fiscal_period.fiscal_period_id = uuid.uuid4()
        mock_db.scalar.side_effect = [
            None,
            mock_item,
            wh_id,
            fiscal_period,
            None,
            None,
            None,
        ]

        # Simulate flush() populating request_id on added MR objects
        added_objects: list = []
        mock_db.add.side_effect = lambda obj: added_objects.append(obj)

        def simulate_flush() -> None:
            for obj in added_objects:
                if hasattr(obj, "request_id") and obj.request_id is None:
                    obj.request_id = uuid.uuid4()

        mock_db.flush.side_effect = simulate_flush

        # Mock numbering service
        with patch(
            "app.services.finance.common.numbering.SyncNumberingService"
        ) as mock_numbering_cls:
            mock_numbering = MagicMock()
            mock_numbering.generate_next_number.return_value = "MAT-MR-2026-00001"
            mock_numbering_cls.return_value = mock_numbering

            source_request_id = uuid.uuid4()
            payload = SubMaterialRequestPayload(
                source_request_id=source_request_id,
                request_type="ISSUE",
                status="issued",
                items=[
                    SubMaterialRequestItemPayload(
                        item_code="CABLE-01",
                        quantity=Decimal("10"),
                        uom="METER",
                        from_warehouse_code="Stores - DT",
                    )
                ],
                remarks="Needed for installation",
                schedule_date="2026-03-01",
            )

            with patch(
                "app.services.inventory.transaction.InventoryTransactionService.get_current_balance",
                return_value=Decimal("999"),
            ):
                with patch.object(service, "_post_sub_issue_transaction"):
                    result = service.create_material_request(org_id, payload)

        assert result.request_number == "MAT-MR-2026-00001"
        assert result.status == "ISSUED"
        assert result.source_request_id == str(source_request_id)
        assert result.request_id is not None
        # Header is explicitly added; lines are attached through relationship append
        assert mock_db.add.call_count >= 1

    def test_create_material_request_invalid_item(self, service, org_id, mock_db):
        """Should raise ValueError when item_code not found."""
        mock_db.scalar.return_value = None

        payload = SubMaterialRequestPayload(
            source_request_id=uuid.uuid4(),
            request_type="ISSUE",
            status="issued",
            items=[
                SubMaterialRequestItemPayload(
                    item_code="NONEXISTENT",
                    quantity=Decimal("1"),
                    from_warehouse_code="Stores - DT",
                )
            ],
        )

        with pytest.raises(ValueError, match="Item not found: NONEXISTENT"):
            service.create_material_request(org_id, payload)

    def test_create_material_request_invalid_type(self, service, org_id, mock_db):
        """Should raise ValueError for unknown request_type."""
        mock_db.scalar.return_value = None  # No existing MR

        with pytest.raises(ValidationError, match="request_type"):
            SubMaterialRequestPayload(
                source_request_id=uuid.uuid4(),
                request_type="UNKNOWN",
                status="issued",
                items=[
                    SubMaterialRequestItemPayload(
                        item_code="ITEM001",
                        quantity=Decimal("1"),
                        from_warehouse_code="Stores - DT",
                    )
                ],
            )

    def test_create_material_request_project_ticket_linking(
        self, service, org_id, mock_db
    ):
        """Should resolve project and ticket Sub IDs."""
        mock_item = MagicMock()
        mock_item.item_id = uuid.uuid4()
        mock_item.base_uom = "Nos"
        mock_item.track_lots = False
        mock_item.organization_id = org_id
        mock_item.item_code = "ITEM001"
        mock_db.get.return_value = mock_item
        project_id = uuid.uuid4()
        ticket_id = uuid.uuid4()
        wh_id = uuid.uuid4()
        fiscal_period = MagicMock()
        fiscal_period.fiscal_period_id = uuid.uuid4()
        mock_db.scalar.side_effect = [
            None,
            mock_item,
            wh_id,
            fiscal_period,
            None,
            None,
            None,
        ]

        # Simulate flush() populating request_id on added MR objects
        added_objects: list = []
        mock_db.add.side_effect = lambda obj: added_objects.append(obj)

        def simulate_flush() -> None:
            for obj in added_objects:
                if hasattr(obj, "request_id") and obj.request_id is None:
                    obj.request_id = uuid.uuid4()

        mock_db.flush.side_effect = simulate_flush

        with patch.object(
            service, "_resolve_project_id", return_value=project_id
        ) as mock_resolve_proj:
            with patch.object(
                service, "_resolve_ticket_id", return_value=ticket_id
            ) as mock_resolve_ticket:
                with patch.object(service, "_resolve_employee_id", return_value=None):
                    with patch(
                        "app.services.finance.common.numbering.SyncNumberingService"
                    ) as mock_numbering_cls:
                        mock_numbering = MagicMock()
                        mock_numbering.generate_next_number.return_value = (
                            "MAT-MR-2026-00002"
                        )
                        mock_numbering_cls.return_value = mock_numbering

                        payload = SubMaterialRequestPayload(
                            source_request_id=uuid.uuid4(),
                            request_type="ISSUE",
                            status="issued",
                            items=[
                                SubMaterialRequestItemPayload(
                                    item_code="ITEM001",
                                    quantity=Decimal("3"),
                                    from_warehouse_code="Stores - DT",
                                )
                            ],
                            project_source_reference="proj-sub-123",
                            ticket_source_reference="ticket-sub-456",
                        )

                        with patch(
                            "app.services.inventory.transaction.InventoryTransactionService.get_current_balance",
                            return_value=Decimal("999"),
                        ):
                            with patch.object(service, "_post_sub_issue_transaction"):
                                service.create_material_request(org_id, payload)

        mock_resolve_proj.assert_called_once_with(org_id, "proj-sub-123")
        mock_resolve_ticket.assert_called_once_with(org_id, "ticket-sub-456")

    def test_create_material_request_issued_posts_issue_transactions(
        self, service, org_id, mock_db
    ):
        """Should post inventory issues when Sub status is issued."""
        from app.models.inventory.material_request import MaterialRequestStatus

        mock_item = MagicMock()
        mock_item.item_id = uuid.uuid4()
        mock_item.base_uom = "Nos"
        mock_item.track_lots = False
        mock_item.organization_id = org_id
        mock_item.item_code = "ITEM001"
        mock_db.get.return_value = mock_item
        fiscal_period = MagicMock()
        fiscal_period.fiscal_period_id = uuid.uuid4()
        wh_id = uuid.uuid4()
        line_id = uuid.uuid4()

        # locked existing MR lookup -> item lookup -> warehouse lookup -> fiscal period lookup
        mock_db.scalar.side_effect = [
            None,
            mock_item,
            wh_id,
            fiscal_period,
            None,
            None,
            None,
        ]

        added_objects: list = []
        mock_db.add.side_effect = lambda obj: added_objects.append(obj)

        def simulate_flush() -> None:
            for obj in added_objects:
                if hasattr(obj, "request_id") and obj.request_id is None:
                    obj.request_id = uuid.uuid4()

        mock_db.flush.side_effect = simulate_flush

        with patch(
            "app.services.finance.common.numbering.SyncNumberingService"
        ) as mock_numbering_cls:
            mock_numbering = MagicMock()
            mock_numbering.generate_next_number.return_value = "MAT-MR-2026-00003"
            mock_numbering_cls.return_value = mock_numbering
            with patch.object(
                service,
                "_snapshot_material_request_lines",
                return_value=[
                    {
                        "line_id": line_id,
                        "sequence": 1,
                        "item_id": mock_item.item_id,
                        "warehouse_id": wh_id,
                        "requested_qty": Decimal("2"),
                        "uom": "Nos",
                    }
                ],
            ):
                with patch.object(
                    service, "_post_sub_issue_transaction"
                ) as mock_issue_post:
                    payload = SubMaterialRequestPayload(
                        source_request_id=uuid.uuid4(),
                        request_type="ISSUE",
                        status="issued",
                        items=[
                            SubMaterialRequestItemPayload(
                                item_code="ITEM001",
                                quantity=Decimal("2"),
                                from_warehouse_code="Stores - DT",
                            )
                        ],
                    )

                    with patch(
                        "app.services.inventory.transaction.InventoryTransactionService.get_current_balance",
                        return_value=Decimal("999"),
                    ):
                        result = service.create_material_request(org_id, payload)

        assert result.status == MaterialRequestStatus.ISSUED.value
        mock_issue_post.assert_called_once()

    def test_post_sub_issue_transaction_passes_selected_serials(
        self, service, org_id, mock_db
    ):
        """Selected Sub serials should be passed to inventory issue posting."""
        from app.models.inventory.item import Item
        from app.services.inventory.transaction import TransactionInput

        item_id = uuid.uuid4()
        warehouse_id = uuid.uuid4()
        fiscal_period_id = uuid.uuid4()
        user_id = uuid.uuid4()

        item = MagicMock()
        item.item_id = item_id
        item.average_cost = Decimal("50")
        item.base_uom = "Nos"
        item.currency_code = "NGN"
        mock_db.get.return_value = item

        request = MagicMock()
        request.request_id = uuid.uuid4()
        request.request_number = "MAT-MR-2026-00010"
        request.created_by_id = user_id
        line_id = uuid.uuid4()
        request_line = MagicMock(
            item_id=line_id, ordered_qty=Decimal("0"), out_of_stock=False
        )
        request.items = [request_line]

        with patch(
            "app.services.inventory.transaction.InventoryTransactionService.create_issue"
        ) as mock_create_issue:
            service._post_sub_issue_transaction(
                org_id=org_id,
                request=request,
                line={
                    "line_id": line_id,
                    "item_id": item_id,
                    "warehouse_id": warehouse_id,
                    "requested_qty": Decimal("1"),
                    "uom": "Nos",
                    "serial_numbers": ["SN-001"],
                },
                fiscal_period_id=fiscal_period_id,
                transaction_date=datetime.now(UTC),
                created_by_user_id=user_id,
            )

        mock_db.get.assert_called_with(Item, item_id)
        txn_input = mock_create_issue.call_args.args[2]
        assert isinstance(txn_input, TransactionInput)
        assert txn_input.serial_numbers == ["SN-001"]
        assert request_line.ordered_qty == Decimal("1")

    def test_create_material_request_issued_insufficient_stock_pending_stock(
        self, service, org_id, mock_db
    ):
        """Issued Sub requests should park in pending stock when inventory is short."""
        from app.models.inventory.material_request import MaterialRequestStatus

        mock_item = MagicMock()
        mock_item.item_id = uuid.uuid4()
        mock_item.base_uom = "Nos"
        mock_item.track_lots = False
        mock_item.organization_id = org_id
        mock_item.item_code = "ITEM001"
        mock_db.get.return_value = mock_item
        wh_id = uuid.uuid4()
        mock_db.scalar.side_effect = [None, mock_item, wh_id, None, None, None]

        added_objects: list = []
        mock_db.add.side_effect = lambda obj: added_objects.append(obj)

        def simulate_flush() -> None:
            for obj in added_objects:
                if hasattr(obj, "request_id") and obj.request_id is None:
                    obj.request_id = uuid.uuid4()

        mock_db.flush.side_effect = simulate_flush

        with patch(
            "app.services.finance.common.numbering.SyncNumberingService"
        ) as mock_numbering_cls:
            mock_numbering = MagicMock()
            mock_numbering.generate_next_number.return_value = "MAT-MR-2026-00004"
            mock_numbering_cls.return_value = mock_numbering
            with patch(
                "app.services.inventory.transaction.InventoryTransactionService.get_current_balance",
                return_value=Decimal("1"),
            ):
                with patch.object(service, "_post_sub_issue_transaction") as mock_issue:
                    payload = SubMaterialRequestPayload(
                        source_request_id=uuid.uuid4(),
                        request_type="ISSUE",
                        status="issued",
                        items=[
                            SubMaterialRequestItemPayload(
                                item_code="ITEM001",
                                quantity=Decimal("2"),
                                from_warehouse_code="Stores - DT",
                            )
                        ],
                    )

                    result = service.create_material_request(org_id, payload)

        assert result.status == MaterialRequestStatus.PENDING_STOCK.value
        mock_issue.assert_not_called()

    def test_create_material_request_submitted_insufficient_stock_pending_stock(
        self, service, org_id, mock_db
    ):
        """Submitted Sub requests should still be accepted but flagged pending stock."""
        from app.models.inventory.material_request import MaterialRequestStatus

        mock_item = MagicMock()
        mock_item.item_id = uuid.uuid4()
        mock_item.base_uom = "Nos"
        mock_item.track_lots = False
        mock_item.organization_id = org_id
        mock_item.item_code = "ITEM001"
        mock_db.get.return_value = mock_item
        wh_id = uuid.uuid4()
        mock_db.scalar.side_effect = [None, mock_item, wh_id, None, None, None]

        added_objects: list = []
        mock_db.add.side_effect = lambda obj: added_objects.append(obj)

        def simulate_flush() -> None:
            for obj in added_objects:
                if hasattr(obj, "request_id") and obj.request_id is None:
                    obj.request_id = uuid.uuid4()

        mock_db.flush.side_effect = simulate_flush

        with patch(
            "app.services.finance.common.numbering.SyncNumberingService"
        ) as mock_numbering_cls:
            mock_numbering = MagicMock()
            mock_numbering.generate_next_number.return_value = "MAT-MR-2026-00005"
            mock_numbering_cls.return_value = mock_numbering
            with patch(
                "app.services.inventory.transaction.InventoryTransactionService.get_current_balance",
                return_value=Decimal("0"),
            ):
                payload = SubMaterialRequestPayload(
                    source_request_id=uuid.uuid4(),
                    request_type="ISSUE",
                    status="submitted",
                    items=[
                        SubMaterialRequestItemPayload(
                            item_code="ITEM001",
                            quantity=Decimal("2"),
                            from_warehouse_code="Stores - DT",
                        )
                    ],
                )

                result = service.create_material_request(org_id, payload)

        assert result.status == MaterialRequestStatus.PENDING_STOCK.value

    def test_create_material_request_issued_reconcile_existing(
        self, service, org_id, mock_db
    ):
        """Should reject changed duplicate sends for existing source_request_id."""
        from fastapi import HTTPException
        from app.models.inventory.material_request import (
            MaterialRequestStatus,
            MaterialRequestType,
        )

        existing_mr = MagicMock()
        existing_mr.request_id = uuid.uuid4()
        existing_mr.request_number = "MAT-MR-2026-00010"
        existing_mr.status = MaterialRequestStatus.ISSUED
        existing_mr.request_type = MaterialRequestType.ISSUE
        existing_mr.schedule_date = None
        existing_mr.requested_by_id = None
        existing_mr.project_id = None
        existing_mr.ticket_id = None
        existing_mr.remarks = None

        existing_line = MagicMock()
        existing_line.item_id = uuid.uuid4()
        existing_line.sequence = 1
        existing_line.inventory_item_id = uuid.uuid4()
        existing_line.warehouse_id = uuid.uuid4()
        existing_line.requested_qty = Decimal("1")
        existing_line.uom = "Nos"
        existing_mr.items = [existing_line]

        mock_item = MagicMock()
        mock_item.item_id = existing_line.inventory_item_id
        mock_item.base_uom = "Nos"
        mock_item.track_lots = False
        mock_item.organization_id = org_id
        mock_item.item_code = "ITEM001"
        mock_db.get.return_value = mock_item
        wh_id = existing_line.warehouse_id
        mock_db.scalar.side_effect = [existing_mr, mock_item, wh_id]

        payload = SubMaterialRequestPayload(
            source_request_id=uuid.uuid4(),
            request_type="ISSUE",
            status="issued",
            items=[
                SubMaterialRequestItemPayload(
                    item_code="ITEM001",
                    quantity=Decimal("3"),
                    from_warehouse_code="Stores - DT",
                )
            ],
        )

        with pytest.raises(HTTPException) as exc:
            service.create_material_request(org_id, payload)

        assert exc.value.status_code == 409

    def test_pending_stock_request_accepts_status_only_cancellation(
        self, service, org_id
    ):
        from app.models.inventory.material_request import MaterialRequestStatus

        request = MagicMock(
            request_id=uuid.uuid4(),
            request_number="MAT-MR-2026-00020",
            source_reference=str(uuid.uuid4()),
            status=MaterialRequestStatus.PENDING_STOCK,
        )

        with patch.object(
            service, "_emit_sub_material_request_status_changed"
        ) as emit_status:
            result = service._advance_sub_material_request_status(
                org_id=org_id,
                request=request,
                requested_status=MaterialRequestStatus.CANCELLED,
                actor_person_id=None,
            )

        assert result.status == MaterialRequestStatus.CANCELLED.value
        assert request.status == MaterialRequestStatus.CANCELLED
        emit_status.assert_called_once()

    def test_issued_request_is_not_reversed_by_late_cancellation(self, service, org_id):
        from app.models.inventory.material_request import MaterialRequestStatus

        request = MagicMock(
            request_id=uuid.uuid4(),
            request_number="MAT-MR-2026-00021",
            source_reference=str(uuid.uuid4()),
            status=MaterialRequestStatus.ISSUED,
        )

        result = service._advance_sub_material_request_status(
            org_id=org_id,
            request=request,
            requested_status=MaterialRequestStatus.CANCELLED,
            actor_person_id=None,
        )

        assert result.status == MaterialRequestStatus.ISSUED.value

    def test_status_webhook_payload_matches_sub_contract_exactly(self, service):
        from app.models.inventory.material_request import MaterialRequestStatus

        organization_id = uuid.uuid4()
        inventory_item_id = uuid.uuid4()
        line = MagicMock(
            sequence=1,
            serial_numbers=["SN-001"],
            inventory_item_id=inventory_item_id,
            requested_qty=Decimal("1"),
            ordered_qty=Decimal("0"),
            removed_qty=Decimal("0"),
            out_of_stock=False,
        )
        service.db.get.return_value = MagicMock(
            organization_id=organization_id, item_code="ITEM001"
        )
        request = MagicMock(
            source_reference=str(uuid.uuid4()),
            organization_id=organization_id,
            request_id=uuid.uuid4(),
            request_number="MAT-MR-2026-00022",
            updated_at=datetime.now(UTC),
            items=[line],
        )

        payload = service._build_sub_material_request_status_event_payload(
            request,
            old_status=MaterialRequestStatus.PENDING_STOCK,
            new_status=MaterialRequestStatus.CANCELLED,
        ).model_dump(mode="json", exclude_none=True)

        assert set(payload) == {
            "source_request_id",
            "request_id",
            "request_number",
            "old_status",
            "new_status",
            "updated_at",
            "items",
            "fulfillment_version",
        }
        assert payload["fulfillment_version"] == 1
        assert set(payload["items"][0]) == {
            "sequence",
            "serial_numbers",
            "item_code",
            "requested_qty",
            "issued_qty",
            "out_of_stock",
        }
        assert payload["new_status"] == "CANCELLED"


class TestPendingStockMaterialRequestAutomation:
    """Test pending-stock Sub material request automation."""

    def test_process_pending_stock_auto_issues_and_notifies(
        self, service, org_id, mock_db
    ):
        from app.models.inventory.material_request import MaterialRequestStatus

        request = MagicMock()
        request.request_id = uuid.uuid4()
        request.request_number = "MAT-MR-2026-00011"
        request.created_by_id = uuid.uuid4()
        request.requested_by_id = None
        request.status = MaterialRequestStatus.PENDING_STOCK
        request.items = [MagicMock()]
        mock_db.scalars.return_value.unique.return_value.all.return_value = [request]
        mock_db.begin_nested.return_value.__enter__.return_value = None
        mock_db.begin_nested.return_value.__exit__.return_value = None

        with patch.object(
            service,
            "_snapshot_material_request_lines",
            return_value=[
                {
                    "item_id": uuid.uuid4(),
                    "warehouse_id": uuid.uuid4(),
                    "requested_qty": Decimal("1"),
                    "uom": "Nos",
                    "serial_numbers": [],
                }
            ],
        ):
            with patch.object(
                service, "_sub_material_request_has_sufficient_stock", return_value=True
            ):
                with patch.object(
                    service,
                    "_advance_sub_material_request_status",
                    return_value=MagicMock(status=MaterialRequestStatus.ISSUED.value),
                ):
                    with patch.object(
                        service,
                        "_notify_sub_material_request_auto_issued",
                        return_value=True,
                    ):
                        result = service.process_pending_stock_material_requests(org_id)

        assert result["checked"] == 1
        assert result["issued"] == 1
        assert result["notifications_sent"] == 1


class TestGetMaterialRequestBySourceReference:
    """Test get_material_request_by_source_reference."""

    def test_not_found_returns_none(self, service, org_id, mock_db):
        """Should return None when no MR matches the source_request_id."""
        mock_db.scalar.return_value = None

        result = service.get_material_request_by_source_reference(org_id, "nonexistent")

        assert result is None

    def test_found_returns_status(self, service, org_id, mock_db):
        """Should return full status with items when found."""
        from app.models.inventory.material_request import (
            MaterialRequestStatus,
            MaterialRequestType,
        )

        item_id = uuid.uuid4()

        mock_line = MagicMock()
        mock_line.inventory_item_id = item_id
        mock_line.requested_qty = Decimal("10")
        mock_line.ordered_qty = Decimal("0")
        mock_line.removed_qty = Decimal("0")
        mock_line.uom = "PCS"
        mock_line.sequence = 1
        mock_line.out_of_stock = False

        mock_mr = MagicMock()
        mock_mr.request_id = uuid.uuid4()
        mock_mr.request_number = "MAT-MR-2026-00001"
        mock_mr.status = MaterialRequestStatus.SUBMITTED
        mock_mr.request_type = MaterialRequestType.ISSUE
        mock_mr.items = [mock_line]
        mock_mr.created_at = datetime(2026, 2, 10, tzinfo=UTC)
        mock_mr.updated_at = mock_mr.created_at

        # First scalar: MR lookup
        # Then execute for item names
        mock_db.scalar.return_value = mock_mr
        mock_db.execute.return_value.all.return_value = [
            (item_id, "FIBER-CABLE", "Fiber Cable")
        ]

        result = service.get_material_request_by_source_reference(org_id, "sub-mr-123")

        assert result is not None
        assert result.request_number == "MAT-MR-2026-00001"
        assert result.status == "SUBMITTED"
        assert result.request_type == "ISSUE"
        assert len(result.items) == 1
        assert result.items[0].item_name == "Fiber Cable"
        assert result.items[0].requested_qty == Decimal("10")


class TestEnhancedBulkPayloads:
    """Test that enhanced payload fields are accepted."""

    def test_project_payload_service_team_fields(self):
        """SubProjectPayload should accept new service team fields."""
        payload = SubProjectPayload(
            source_reference="test-123",
            name="Test Project",
            status="active",
            service_team_name="Team Alpha",
            service_team_department_id="dept-123",
        )
        assert payload.service_team_name == "Team Alpha"
        assert payload.service_team_department_id == "dept-123"

    def test_project_payload_backward_compatible(self):
        """SubProjectPayload should work without new fields."""
        payload = SubProjectPayload(
            source_reference="test-123",
            name="Test Project",
            status="active",
        )
        assert payload.service_team_name is None
        assert payload.service_team_department_id is None

    def test_ticket_payload_assigned_emails(self):
        """SubTicketPayload should accept assigned_employee_emails."""
        payload = SubTicketPayload(
            source_reference="test-456",
            subject="Test Ticket",
            status="open",
            service_team_name="Team Beta",
            assigned_employee_emails=["john@co.com", "jane@co.com"],
        )
        assert payload.service_team_name == "Team Beta"
        assert len(payload.assigned_employee_emails) == 2

    def test_ticket_payload_backward_compatible(self):
        """SubTicketPayload should work without new fields."""
        payload = SubTicketPayload(
            source_reference="test-456",
            subject="Test Ticket",
            status="open",
        )
        assert payload.assigned_employee_emails == []
        assert payload.description is None
        assert payload.comments == []
        assert payload.activity_log == []

    def test_ticket_payload_accepts_comments_activity_log(self):
        """SubTicketPayload should accept new comments and activity_log fields."""
        payload = SubTicketPayload(
            source_reference="test-456",
            subject="Test Ticket",
            status="open",
            description="Ticket description",
            comments=[{"id": "comment-1", "body": "Investigating"}],
            activity_log=[{"id": "activity-1", "event": "created"}],
        )
        assert payload.description == "Ticket description"
        assert payload.comments[0]["id"] == "comment-1"
        assert payload.activity_log[0]["id"] == "activity-1"

    def test_ticket_payload_accepts_alias_fields(self):
        """SubTicketPayload should accept alternate Sub key names."""
        payload = SubTicketPayload.model_validate(
            {
                "source_reference": "test-456",
                "subject": "Test Ticket",
                "status": "open",
                "body": "Alt description",
                "ticket_comments": [{"id": "comment-1"}],
                "activityLog": [{"kind": "event", "id": "a-1"}],
            }
        )
        assert payload.description == "Alt description"
        assert payload.comments[0]["id"] == "comment-1"
        assert payload.activity_log[0]["id"] == "a-1"

    def test_work_order_payload_assigned_emails(self):
        """SubWorkOrderPayload should accept assigned_employee_emails."""
        payload = SubWorkOrderPayload(
            source_reference="test-789",
            title="Test WO",
            status="active",
            assigned_employee_emails=["tech@co.com"],
        )
        assert len(payload.assigned_employee_emails) == 1

    def test_work_order_payload_backward_compatible(self):
        """SubWorkOrderPayload should work without new fields."""
        payload = SubWorkOrderPayload(
            source_reference="test-789",
            title="Test WO",
            status="active",
        )
        assert payload.assigned_employee_emails == []
